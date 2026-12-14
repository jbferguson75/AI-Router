"""Preview and apply photo-date People names in an organized archive."""

from collections import defaultdict
from datetime import date
import json
import os
from pathlib import Path
import time
from uuid import uuid4
from xml.etree import ElementTree

from agent_store import PHOTO_PEOPLE_BACKFILL_PREFIX, PHOTO_SHORTCUT_SYNC, TOOL_QUEUE_ID
from media_dates import capture_day, photo_capture_date
from photo_agent import EMBEDDED_KEYWORDS, PhotoGallery, XMP_SUBJECT, keyword_sidecar, person_name
from photo_deletion import PHOTO_EXTENSIONS, identity, preview_photo, read_candidate, recursive_files, section_files
from photo_image import capture_exif
from photo_locations import location_keywords
from photo_people import safe_path
from photo_person_rename import IPTC_KEYWORDS, PERSON_TAG, RDF, XMP_FIELDS, archive_section
from photo_relocation import apply, checked, digest, file_digest, plan_link, publish, verify_old_link
from photo_shortcuts import SHORTCUT_EXTENSIONS, local_shortcut, shortcut_target
from rebuild_people_shortcuts import name_key
from tool_progress import ToolProgress


SCAN = PHOTO_PEOPLE_BACKFILL_PREFIX + "scan"
READY, REVIEW, SKIPPED = "backfill_ready", "backfill_date_review", "backfill_skipped"


def labels(value):
    return [value] if isinstance(value, str) else list(value or ())


def known_names(person):
    return sorted({person["name"], *person["aliases"], *person["name_dates"].values()})


def replace_names(values, known, desired):
    if {name for name in values if name_key(name) in known} == set(desired):
        return values
    output = [name for name in values if name_key(name) not in known]
    return output + list(desired)


def photo_metadata(data, path, sidecar, change=None):
    """Read the selected vocabulary or rewrite its entries without touching other tags."""
    names = set()
    embedded = path.suffix.lower() in EMBEDDED_KEYWORDS
    if embedded:
        from pyexiv2 import ImageData

        with ImageData(data) as image:
            xmp, iptc = image.read_xmp(), image.read_iptc()
            fields = [(xmp, XMP_SUBJECT), (xmp, PERSON_TAG), (iptc, IPTC_KEYWORDS)]
            names.update(name for fields_map, key in fields for name in labels(fields_map.get(key)))
            if change:
                tags = change(labels(xmp.get(XMP_SUBJECT)))
                people = change(labels(xmp[PERSON_TAG]), primary_only=True) if PERSON_TAG in xmp else []
                keywords = change(labels(iptc[IPTC_KEYWORDS])) if IPTC_KEYWORDS in iptc else []
                updates = {}
                if tags != labels(xmp.get(XMP_SUBJECT)):
                    updates[XMP_SUBJECT] = tags
                if people != labels(xmp.get(PERSON_TAG)):
                    updates[PERSON_TAG] = people
                if updates:
                    image.modify_xmp(updates)
                iptc_changed = keywords != labels(iptc.get(IPTC_KEYWORDS))
                if iptc_changed:
                    image.modify_iptc({IPTC_KEYWORDS: keywords})
                if updates or iptc_changed:
                    updated = image.get_bytes()
                    with ImageData(updated) as verified:
                        for key, expected in updates.items():
                            if labels(verified.read_xmp().get(key)) != expected:
                                raise ValueError("The updated XMP tags could not be verified.")
                        if iptc_changed and labels(verified.read_iptc().get(IPTC_KEYWORDS)) != keywords:
                            raise ValueError("The updated IPTC tags could not be verified.")
                    if capture_exif(updated) != capture_exif(data):
                        raise ValueError("The photo’s GPS or capture date could not be preserved.")
                    data = updated
    if sidecar is not None or (change and not embedded):
        markup = ElementTree.fromstring(sidecar or keyword_sidecar([]))
        changed = False
        subject_path = f".//{XMP_FIELDS[0]}/{{{RDF}}}Bag"
        if change and not embedded and markup.find(subject_path) is None:
            description = markup.find(f".//{{{RDF}}}Description")
            if description is None:
                raise ValueError("The XMP sidecar has no metadata description.")
            subject = description.find(XMP_FIELDS[0])
            if subject is None:
                subject = ElementTree.SubElement(description, XMP_FIELDS[0])
            ElementTree.SubElement(subject, f"{{{RDF}}}Bag")
        for index, field in enumerate(XMP_FIELDS):
            for bag in markup.findall(f".//{field}/{{{RDF}}}Bag"):
                previous = [node.text for node in bag if node.text]
                names.update(previous)
                if change and (updated_names := change(previous, primary_only=bool(index))) != previous:
                    bag.clear()
                    for name in updated_names:
                        ElementTree.SubElement(bag, f"{{{RDF}}}li").text = name
                    changed = True
        if changed:
            sidecar = ElementTree.tostring(markup, encoding="utf-8", xml_declaration=True)
    return names, data, sidecar


def rewrite(data, path, previous, preferred, aliases, sidecar):
    known = {name_key(name) for name in previous}
    _, result, metadata = photo_metadata(data, path, sidecar, lambda values, primary_only=False: replace_names(
        values, known, [preferred] if primary_only else [preferred, *sorted(aliases)],
    ))
    return result, metadata


def link_matches(path, photo, *, sidecar=False):
    if not safe_path(path) or not path.is_file():
        return False
    if path.suffix.lower() in SHORTCUT_EXTENSIONS:
        return shortcut_target(path) == photo
    target = photo.with_suffix(".xmp") if sidecar else photo
    return target.is_file() and path.samefile(target)


def people_index(year):
    shortcuts, hardlinks = defaultdict(list), defaultdict(list)
    for entry in section_files(year / "People"):
        if entry.suffix.lower() in SHORTCUT_EXTENSIONS:
            if target := shortcut_target(entry):
                shortcuts[target].append({"path": str(entry), "identity": identity(entry.stat()),
                                          "digest": file_digest(entry)})
        elif entry.suffix.lower() in PHOTO_EXTENSIONS | {".xmp"}:
            file_id = identity(entry.stat())
            if file_id[1]:
                hardlinks[tuple(file_id)].append({"path": str(entry), "identity": file_id})
    return shortcuts, hardlinks


def selected_links(photo, names, preferred, links):
    folder = checked(photo.parents[2] / "People" / person_name(preferred))
    selected = [link for link in links if name_key(Path(link["path"]).parent.name) in names]
    moves = []
    for link in selected:
        path = Path(link["path"])
        if path.parent == folder:
            continue
        destination = checked(folder / path.name)
        if destination.exists() and not link_matches(destination, photo, sidecar=link.get("sidecar", False)):
            raise ValueError(f"A different People entry already uses {destination.name} in {folder.name}.")
        moves.append(link | {"destination": str(destination)})
    if not selected:
        filename = f"{photo.name}.lnk" if os.name == "nt" else photo.name
        destination = checked(folder / filename)
        if destination.exists() and not link_matches(destination, photo):
            raise ValueError(f"A different People entry already uses {filename} in {folder.name}.")
        moves.append({"destination": str(destination)})
    return moves


class PeopleBackfill:
    def __init__(self, store):
        self.store = store
        self.gallery = PhotoGallery(store)

    def queue(self, folder, person_key):
        if not folder.strip():
            raise ValueError("Choose the organized photo archive or a folder within it.")
        root = Path(folder.strip()).expanduser().resolve(strict=True)
        if not root.is_dir():
            raise ValueError("Choose an existing folder.")
        person = self.gallery.person_details().get(person_key)
        if not person or not person["name_dates"]:
            raise ValueError("Select a person with a saved name change date.")
        run, now = uuid4().hex, time.time()
        result = {"root": str(root), "person_key": person_key, "person": person}
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT OR IGNORE INTO agents (id, kind, name, settings, enabled)
                VALUES (?, 'tools', 'Tools', '{}', 0)""", (TOOL_QUEUE_ID,))
            if db.execute("""SELECT 1 FROM jobs WHERE agent_id = ? AND item GLOB ?
                AND status IN ('queued', 'running')""", (TOOL_QUEUE_ID, PHOTO_PEOPLE_BACKFILL_PREFIX + "*")).fetchone():
                return False
            db.execute("""INSERT INTO jobs (id, agent_id, item, version, result, updated, discovered)
                VALUES (?, ?, ?, ?, ?, ?, ?)""", (run, TOOL_QUEUE_ID, SCAN, run, json.dumps(result), now, now))
        return True

    def latest(self):
        with self.store.connect() as db:
            row = db.execute("""SELECT * FROM jobs WHERE agent_id = ? AND item = ?
                ORDER BY discovered DESC, rowid DESC LIMIT 1""", (TOOL_QUEUE_ID, SCAN)).fetchone()
            return self.store.decode_job(row) if row else None

    def counts(self, run):
        with self.store.connect() as db:
            return dict(db.execute("""SELECT status, COUNT(*) FROM jobs
                WHERE agent_id = ? AND version = ? AND item != ? GROUP BY status""", (TOOL_QUEUE_ID, run, SCAN)))

    def photos(self, run, state, offset=0, limit=80):
        with self.store.connect() as db:
            rows = db.execute("""SELECT * FROM jobs WHERE agent_id = ? AND version = ? AND item != ?
                AND status = ? ORDER BY item LIMIT ? OFFSET ?""", (TOOL_QUEUE_ID, run, SCAN, state, limit, offset))
            return [self.store.decode_job(row) for row in rows]

    def scan(self, job):
        progress = ToolProgress(self.store, job)
        progress("Preparing the People backfill preview")
        result = job["result"]
        root = Path(result["root"])
        if not root.is_dir() or not safe_path(root):
            raise ValueError("The selected folder is unavailable.")
        vocabulary = {name_key(name) for name in known_names(result["person"])}
        indexed, seen, entries, errors = {}, set(), [], []
        checked_count = 0
        for path in recursive_files(root, lambda error: errors.append(str(error))):
            if path.suffix.lower() not in PHOTO_EXTENSIONS or not archive_section(path, "Locations"):
                continue
            progress("Preparing the People backfill preview", checked_count, current=path.name)
            try:
                data, snapshot = read_candidate(root, path, recursive=True)
                file_id = tuple(snapshot["identity"])
                if file_id[1] and file_id in seen:
                    continue
                seen.add(file_id)
                checked_count += 1
                year = path.parents[2]
                if year not in indexed:
                    indexed[year] = people_index(year)
                shortcuts, hardlinks = indexed[year]
                links = list(shortcuts.get(path, ())) + list(hardlinks.get(file_id, ()))
                sidecar_path = path.with_suffix(".xmp")
                sidecar_hash = file_digest(sidecar_path)
                sidecar = sidecar_path.read_bytes() if sidecar_hash else None
                if sidecar is not None:
                    links.extend(link | {"sidecar": True} for link in hardlinks.get(tuple(identity(sidecar_path.stat())), ()))
                tags, _, _ = photo_metadata(data, path, sidecar)
                place_tags = {name_key(name) for name in location_keywords(path.parent.name)}
                in_tags = {name for name in tags if name_key(name) in vocabulary and name_key(name) not in place_tags}
                if not in_tags and not any(name_key(Path(link["path"]).parent.name) in vocabulary for link in links):
                    continue
                capture = capture_day(photo_capture_date(data))
                snapshot.update(root=str(root), links=links, before=sorted(in_tags), capture_date=capture.isoformat() if capture else None,
                                sidecar=sidecar_hash)
                if capture:
                    proposed = self.plan(snapshot, result["person"], data, sidecar)
                    if proposed is not None:
                        entries.append((READY, proposed))
                else:
                    entries.append((REVIEW, snapshot))
            except (OSError, RuntimeError, ValueError, SyntaxError) as error:
                errors.append(f"{path.relative_to(root)} · {error}")
        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.executemany("""INSERT OR IGNORE INTO jobs (id, agent_id, item, version, status, result, updated, discovered)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", ((uuid4().hex, TOOL_QUEUE_ID, PHOTO_PEOPLE_BACKFILL_PREFIX + photo["path"],
                job["id"], state, json.dumps(photo), now, now) for state, photo in entries))
            completed = result | {"scanned": checked_count, "issues": len(errors), "examples": errors[:20]}
            self.store.transition(job["id"], "running", "done", completed, connection=db)
        return "done", completed

    @staticmethod
    def plan(snapshot, person, data, sidecar):
        path = Path(snapshot["path"])
        preferred, aliases = PhotoGallery.names_for_date(person, snapshot["capture_date"])
        names = known_names(person)
        moves = selected_links(path, {name_key(name) for name in names}, preferred, snapshot["links"])
        previous = [name for name in names if name_key(name) not in {name_key(word) for word in location_keywords(path.parent.name)}]
        tagged, metadata = rewrite(data, path, previous, preferred, aliases, sidecar)
        if tagged == data and metadata == sidecar and not moves:
            return None
        stat = path.stat()
        plan = {
            "target": str(path), "links": [plan_link(link, path, path) for link in snapshot["links"] if not link.get("digest")],
            "sha256": digest(tagged), "sidecar": snapshot["sidecar"],
            "metadata": metadata.decode("utf-8") if metadata != sidecar else None,
            "previous": previous, "protected": aliases, "timestamps": [stat.st_atime_ns, stat.st_mtime_ns],
        }
        return snapshot | {"confirmed": preferred, "after": [preferred, *aliases], "aliases": aliases,
                           "moves": moves, "relocation": plan}

    def review(self, scan, job, capture):
        if job["version"] != scan["id"]:
            raise ValueError("This photo belongs to a different preview.")
        if capture is None:
            return self.store.transition(job["id"], REVIEW, SKIPPED, job["result"])
        snapshot = job["result"]
        data = preview_photo(Path(snapshot["root"]), snapshot)
        path = Path(snapshot["path"])
        sidecar_path = path.with_suffix(".xmp")
        if file_digest(sidecar_path) != snapshot["sidecar"]:
            raise ValueError("The photo’s sidecar changed. Make a new preview.")
        sidecar = sidecar_path.read_bytes() if snapshot["sidecar"] else None
        result = self.plan(snapshot | {"capture_date": capture.isoformat()}, scan["result"]["person"], data, sidecar)
        return self.store.transition(job["id"], REVIEW, READY if result else SKIPPED, result or snapshot)

    def approve(self, scan):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            latest = db.execute("""SELECT id FROM jobs WHERE agent_id = ? AND item = ?
                ORDER BY discovered DESC, rowid DESC LIMIT 1""", (TOOL_QUEUE_ID, SCAN)).fetchone()
            if not latest or latest["id"] != scan["id"]:
                raise ValueError("A newer preview is available. Review its changes before applying.")
            people, _ = self.gallery._person_catalog(db)
            current = people.get(scan["result"]["person_key"])
            expected = scan["result"]["person"]
            if current is None or any(current.get(key) != expected[key] for key in ("name", "aliases", "name_dates")):
                raise ValueError("The person’s names changed. Make a new preview before applying.")
            args = (TOOL_QUEUE_ID, scan["id"])
            if db.execute("SELECT 1 FROM jobs WHERE agent_id = ? AND version = ? AND status = ?", (*args, REVIEW)).fetchone():
                raise ValueError("Review or skip every photo with a missing capture date first.")
            return db.execute("""UPDATE jobs SET status = 'queued', updated = ? WHERE agent_id = ? AND version = ?
                AND status = ?""", (time.time(), *args, READY)).rowcount

    def process(self, job):
        if job["item"] == SCAN:
            return self.scan(job)
        result = job["result"]
        path = Path(result["path"])
        self.preflight(path, result["moves"], tagged=result.get("tags_applied", False))
        if not result.get("tags_applied"):
            sidecar = path.with_suffix(".xmp")
            if file_digest(path) == result["digest"] and file_digest(sidecar) != result["sidecar"]:
                raise ValueError("The photo’s sidecar changed. Make a new preview.")
            apply(result, rewrite=rewrite)
            return "queued", result | {"tags_applied": True}
        if file_digest(path) != result["relocation"]["sha256"]:
            raise ValueError("The photo changed before its People shortcuts could be moved.")
        for move in result["moves"]:
            self.move_link(path, move)
        self.update_outputs(path, result)
        return "done", result

    @staticmethod
    def preflight(photo, moves, *, tagged):
        for move in moves:
            dest = checked(Path(move["destination"]))
            is_sidecar = move.get("sidecar", False)
            if dest.exists() and not link_matches(dest, photo, sidecar=is_sidecar):
                raise ValueError(f"A different entry now uses {dest.name}.")
            if "path" in move:
                source = checked(Path(move["path"]))
                if source.exists():
                    if move.get("digest"):
                        verify_old_link(source, move)
                    elif not link_matches(source, photo, sidecar=is_sidecar):
                        if tagged or identity(source.stat()) != move["identity"]:
                            raise ValueError(f"The People entry changed: {source.name}.")
                elif not link_matches(dest, photo, sidecar=is_sidecar):
                    raise ValueError(f"The original People entry disappeared: {source.name}.")

    @staticmethod
    def move_link(photo, move):
        dest = checked(Path(move["destination"]))
        source = checked(Path(move["path"])) if "path" in move else None
        sidecar = move.get("sidecar", False)
        if not link_matches(dest, photo, sidecar=sidecar):
            dest.parent.mkdir(parents=True, exist_ok=True)
            if source and move.get("digest"):
                verify_old_link(source, move)
                publish(dest, source.read_bytes())
            elif dest.suffix.lower() == ".lnk":
                publish(dest, local_shortcut(photo, dest.parent))
            else:
                dest.hardlink_to(photo.with_suffix(".xmp") if sidecar else photo)
        if not link_matches(dest, photo, sidecar=sidecar):
            raise ValueError(f"Could not verify the People entry at {dest.name}.")
        if source and source.exists():
            if move.get("digest"):
                verify_old_link(source, move)
            elif not link_matches(source, photo, sidecar=sidecar):
                raise ValueError(f"The previous People entry changed: {source.name}.")
            source.unlink()

    def update_outputs(self, path, result):
        plan = result["relocation"]
        known = {name_key(name) for name in plan["previous"]}
        moves = [move for move in result["moves"] if not move.get("sidecar")]
        remapped = {move["path"]: move["destination"] for move in moves if "path" in move}
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""SELECT id, result FROM jobs WHERE json_extract(result, '$.outputs[0]') = ?""",
                              (str(path),)).fetchall()
            for row in rows:
                recorded = json.loads(row["result"])
                recorded["tags"] = replace_names(recorded.get("tags", []), known, [result["confirmed"]])
                recorded["person_aliases"] = replace_names(recorded.get("person_aliases", []), known, result["aliases"])
                outputs = [remapped.get(value, value) for value in recorded["outputs"]]
                recorded["outputs"] = list(dict.fromkeys(outputs + [move["destination"] for move in moves]))
                if recorded.get("embedded_sha256"):
                    recorded["embedded_sha256"] = plan["sha256"]
                db.execute("UPDATE jobs SET result = ? WHERE id = ?", (json.dumps(recorded), row["id"]))
            for row in db.execute("""SELECT id, result FROM jobs WHERE item = ?
                AND json_extract(result, '$.primary') = ? AND status IN ('queued', 'failed')""",
                (PHOTO_SHORTCUT_SYNC, str(path))).fetchall():
                pending = json.loads(row["result"])
                directories = {str(Path(old).parent): str(Path(new).parent) for old, new in remapped.items()}
                pending["directories"] = list(dict.fromkeys(directories.get(value, value) for value in pending["directories"]))
                pending["capture_date"] = result["capture_date"]
                db.execute("UPDATE jobs SET result = ? WHERE id = ?", (json.dumps(pending), row["id"]))
