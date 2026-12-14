"""Scan photo folders for missing and learned locations, then review each photo."""

import json
from pathlib import Path
import re
import time
from uuid import uuid4

from PIL import Image

from agent_store import PHOTO_LOCATION_REVIEW_PREFIX, TOOL_QUEUE_ID
from photo_agent import PhotoGallery
from photo_deletion import PHOTO_EXTENSIONS, preview_photo, read_candidate, recursive_files
from photo_image import open_photo_image
from photo_locations import city_folder_name, nearest_city, nearest_saved_place_entry, normalize_location_name, photo_coordinates
from tool_progress import ToolProgress
from photo_relocation import apply, prepare, refresh_links


SCAN_ITEM = PHOTO_LOCATION_REVIEW_PREFIX + "scan"
REVIEW = "location_tool_review"
REVIEWED = "location_tool_reviewed"


def archived_location(path):
    if (len(path.parents) >= 3 and path.parents[1].name == "Locations"
            and re.fullmatch(r"[0-9]{4}", path.parents[2].name)):
        return path.parent.name
    return None


def embedded_location(data):
    try:
        from pyexiv2 import ImageData

        with ImageData(data) as image:
            xmp = image.read_xmp()
            iptc = image.read_iptc()
        city = xmp.get("Xmp.photoshop.City") or iptc.get("Iptc.Application2.City")
        region = (xmp.get("Xmp.photoshop.State") or iptc.get("Iptc.Application2.ProvinceState")
                  or xmp.get("Xmp.photoshop.Country") or iptc.get("Iptc.Application2.CountryName"))
        if isinstance(city, str):
            return normalize_location_name(f"{city}, {region}" if isinstance(region, str) and region else city)
    except (ImportError, OSError, RuntimeError, ValueError):
        pass
    return None


def pending_location(candidate, places):
    coordinates = candidate["coordinates"]
    if coordinates is not None:
        anchor = nearest_saved_place_entry(*coordinates, places)
        if anchor is not None:
            return anchor[2], list(anchor[:2])
    elif key := candidate.get("anchor"):
        for latitude, longitude, name in places:
            if [latitude, longitude] == key:
                return name, key
    return candidate["location"], None


class PhotoLocationReview:
    def __init__(self, store):
        self.store = store
        self.gallery = PhotoGallery(store)

    def queue_folder(self, folder):
        if not folder.strip():
            raise ValueError("Choose a folder with photos to review.")
        root = Path(folder.strip()).expanduser().resolve(strict=True)
        if not root.is_dir():
            raise ValueError("Choose an existing folder with photos to review.")
        scan = uuid4().hex
        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT OR IGNORE INTO agents (id, kind, name, settings, enabled)
                VALUES (?, 'tools', 'Tools', '{}', 0)""", (TOOL_QUEUE_ID,))
            if db.execute("""SELECT 1 FROM jobs WHERE agent_id = ? AND item = ?
                AND status IN ('queued', 'running') LIMIT 1""", (TOOL_QUEUE_ID, SCAN_ITEM)).fetchone():
                return None
            db.execute("""INSERT INTO jobs (id, agent_id, item, version, result, updated, discovered)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (scan, TOOL_QUEUE_ID, SCAN_ITEM, scan, json.dumps({"root": str(root)}), now, now))
        return str(root)

    def latest_scans(self):
        with self.store.connect() as db:
            rows = db.execute("""SELECT * FROM jobs WHERE agent_id = ? AND item = ?
                ORDER BY discovered DESC, rowid DESC""", (TOOL_QUEUE_ID, SCAN_ITEM))
            scans = {}
            for row in rows:
                job = self.store.decode_job(row)
                scans.setdefault(job["result"]["root"], job)
            return scans

    def pending(self, scan_id, limit=100):
        with self.store.connect() as db:
            rows = db.execute("""SELECT * FROM jobs WHERE agent_id = ? AND version = ? AND status = ?
                ORDER BY item LIMIT ?""", (TOOL_QUEUE_ID, scan_id, REVIEW, limit)).fetchall()
            return [self.store.decode_job(row) for row in rows], self.gallery._saved_places(db)

    def corrections(self, scan_id):
        with self.store.connect() as db:
            rows = db.execute("""SELECT * FROM jobs WHERE agent_id = ? AND version = ?
                AND json_extract(result, '$.apply_correction') = 1
                ORDER BY (status = 'failed') DESC, updated DESC LIMIT 12""",
                (TOOL_QUEUE_ID, scan_id))
            return [self.store.decode_job(row) for row in rows]

    def correction_counts(self, scan_id):
        with self.store.connect() as db:
            return dict(db.execute("""SELECT status, COUNT(*) FROM jobs WHERE agent_id = ? AND version = ?
                AND json_extract(result, '$.apply_correction') = 1 GROUP BY status""", (TOOL_QUEUE_ID, scan_id)))

    def process(self, job):
        if job["item"] == SCAN_ITEM:
            return self.scan(job)
        result = job["result"]
        if "relocation" not in result:
            return "queued", result | {"relocation": prepare(self.store, job, result)}
        plan = result["relocation"]
        links = refresh_links(result)
        if links != plan["links"]:
            return "queued", result | {"relocation": plan | {"links": links}}
        apply(result)
        path = result["path"]
        destination = plan["target"]
        remapped = {link["path"]: link["destination"] for link in plan["links"]}
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""SELECT id, result FROM jobs WHERE json_extract(result, '$.outputs[0]') = ?""",
                              (path,)).fetchall()
            for row in rows:
                exported = json.loads(row["result"])
                exported["city"] = result["confirmed"]
                outputs = [remapped.get(value, value) for value in exported["outputs"][1:]]
                if result["organized"]:
                    outputs = [value for value in outputs if Path(value).is_file()]
                    outputs.extend(link["destination"] for link in links if not link.get("sidecar"))
                exported["outputs"] = list(dict.fromkeys([destination, *outputs]))
                if exported.get("embedded_sha256"):
                    exported["embedded_sha256"] = plan["sha256"]
                db.execute("UPDATE jobs SET result = ? WHERE id = ?", (json.dumps(exported), row["id"]))
            db.execute("""UPDATE jobs SET result = json_set(result, '$.primary', ?), available = 0
                WHERE item = 'photo-shortcuts:sync' AND json_extract(result, '$.primary') = ?
                  AND status IN ('queued', 'failed')""", (destination, path))
            if result["coordinates"] is None:
                db.execute("""INSERT INTO shared_photo_location_decisions (digest, name) VALUES (?, ?)
                    ON CONFLICT (digest) DO UPDATE SET name = excluded.name""", (plan["sha256"], result["confirmed"]))
            completed = result | {"destination": destination}
            self.store.transition(job["id"], "running", REVIEWED, completed, connection=db)
        return REVIEWED, completed

    def scan(self, job):
        progress = ToolProgress(self.store, job)
        progress("Checking photo locations")
        root = Path(job["result"]["root"])
        if root.resolve() != root or not root.is_dir():
            raise ValueError("The selected folder is unavailable.")
        with self.store.connect() as db:
            places = self.gallery._saved_places(db)
            decisions = dict(db.execute("SELECT digest, name FROM shared_photo_location_decisions"))
            active = {
                path for row in db.execute("""SELECT json_extract(result, '$.path'),
                    json_extract(result, '$.relocation.target') FROM jobs WHERE agent_id = ?
                    AND status IN ('queued', 'running', 'failed')
                    AND json_extract(result, '$.apply_correction') = 1""", (TOOL_QUEUE_ID,))
                for path in row if path
            }
        entries, errors, seen = [], [], set()
        total = 0
        for path in recursive_files(root, lambda error: errors.append(str(error)[:300])):
            if path.suffix.lower() not in PHOTO_EXTENSIONS or str(path) in active:
                continue
            progress("Checking photo locations", total + len(errors), current=path.name)
            try:
                data, candidate = read_candidate(root, path, recursive=True)
                file_id = tuple(candidate["identity"])
                if file_id[1] and file_id in seen:
                    continue
                seen.add(file_id)
                coordinates = photo_coordinates(data)
                if coordinates is None:
                    with open_photo_image(data) as image:
                        image.verify()
                candidate["coordinates"] = coordinates
                candidate["root"] = str(root)
                if self.classify(path, data, candidate, places, decisions):
                    entries.append(candidate)
                total += 1
            except (OSError, RuntimeError, SyntaxError, ValueError, Image.DecompressionBombError) as error:
                errors.append(f"{path.name} · {error}"[:300])
        now = time.time()
        result = job["result"] | {"total": total, "candidates": len(entries), "unreadable": len(errors),
                                  "examples": errors[:5]}
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.executemany("""INSERT OR IGNORE INTO jobs
                (id, agent_id, item, version, status, result, updated, discovered) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                ((uuid4().hex, TOOL_QUEUE_ID, PHOTO_LOCATION_REVIEW_PREFIX + entry["path"], job["id"],
                  REVIEW, json.dumps(entry), now, now) for entry in entries))
            self.store.transition(job["id"], "running", "done", result, connection=db)
        return "done", result

    @staticmethod
    def classify(path, data, candidate, places, decisions):
        coordinates = candidate["coordinates"]
        archive = archived_location(path)
        label = decisions.get(candidate["digest"]) or archive or embedded_location(data)
        if label and label.casefold() == "unknown":
            label = None
        candidate["location"] = label
        if coordinates is not None:
            place = nearest_saved_place_entry(*coordinates, places)
            if label is None and (archive or place):
                return True
            city = nearest_city(*coordinates)
            if place and (not label or not city or city_folder_name(city).casefold() != city_folder_name(label).casefold()
                          or place[2].casefold() == label.casefold()):
                return True
            if archive and label and (not city or city_folder_name(city).casefold() != label.casefold()):
                return True
            return label is None and city is None

        matches = [place for place in places if label and city_folder_name(place[2]).casefold() == label.casefold()]
        if len(matches) == 1:
            candidate["anchor"] = list(matches[0][:2])
        return not label or bool(archive or matches or candidate["digest"] in decisions)

    def decide(self, job, expected, name, *, modified, apply_to_matches=False):
        """Save a decision and return the number of photos accepted for it."""
        name = normalize_location_name(name) if modified else None
        if modified and not name:
            raise ValueError("Enter a replacement location name.")
        if apply_to_matches and not modified:
            raise ValueError("Use Save correction to apply the location to matching photos.")
        candidate = job["result"]
        preview_photo(Path(candidate["root"]), candidate)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT version FROM jobs WHERE id = ? AND agent_id = ? AND status = ?",
                             (job["id"], TOOL_QUEUE_ID, REVIEW)).fetchone()
            if row is None:
                return 0
            places = self.gallery._saved_places(db)
            current = pending_location(candidate, places)
            if current != expected:
                return 0
            default, anchor = current
            if not modified:
                name = default
            correction = bool(name and (modified or name != candidate["location"]))
            if correction and db.execute("""SELECT 1 FROM jobs WHERE agent_id = ? AND item = ?
                    AND status IN ('queued', 'running', 'failed')
                    AND json_extract(result, '$.apply_correction') = 1 LIMIT 1""",
                    (TOOL_QUEUE_ID, job["item"])).fetchone():
                raise ValueError("A correction for this photo is already pending. Check Saved corrections.")
            matches = [(job["id"], candidate, correction)]
            if apply_to_matches:
                if anchor is None:
                    raise ValueError("Choose a photo that matches an existing custom location to use this option.")
                rows = db.execute("""SELECT pending.id, pending.result FROM jobs AS pending
                    WHERE pending.agent_id = ? AND pending.version = ? AND pending.status = ? AND pending.id != ?
                    AND NOT EXISTS (SELECT 1 FROM jobs AS active WHERE active.agent_id = pending.agent_id
                        AND active.item = pending.item AND active.status IN ('queued', 'running', 'failed')
                        AND json_extract(active.result, '$.apply_correction') = 1)""",
                    (TOOL_QUEUE_ID, row["version"], REVIEW, job["id"]))
                for pending in rows:
                    other = json.loads(pending["result"])
                    if pending_location(other, places)[1] == anchor:
                        matches.append((pending["id"], other, True))
            if name and name != default and (coordinates := anchor or candidate["coordinates"]) is not None:
                db.execute("""INSERT INTO shared_photo_places (latitude, longitude, name) VALUES (?, ?, ?)
                    ON CONFLICT (latitude, longitude) DO UPDATE SET name = excluded.name""", (*coordinates, name))
                self.gallery._queue_location_reviews(db)
            for photo_id, photo, needs_correction in matches:
                if photo["coordinates"] is None:
                    db.execute("""INSERT INTO shared_photo_location_decisions (digest, name) VALUES (?, ?)
                        ON CONFLICT (digest) DO UPDATE SET name = excluded.name""", (photo["digest"], name))
                result = photo | {"confirmed": name}
                if needs_correction:
                    result.update(apply_correction=True, organized=archived_location(Path(photo["path"])) is not None)
                self.store.transition(photo_id, REVIEW, "queued" if needs_correction else REVIEWED, result, connection=db)
            return len(matches)
