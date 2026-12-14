"""Rename a shared person and replace their tags in a selected photo folder."""

import json
from pathlib import Path
import re
import time
from uuid import uuid4
from xml.etree import ElementTree

from agent_store import PHOTO_PERSON_RENAME_PREFIX, TOOL_QUEUE_ID
from photo_agent import EMBEDDED_KEYWORDS, XMP_SUBJECT, PhotoGallery, person_alias, person_name
from photo_deletion import PHOTO_EXTENSIONS, read_candidate, recursive_files
from photo_image import capture_exif
from photo_people import consolidate_people_links, person_folders, replace_people_paths, safe_path
from photo_relocation import apply, digest, file_digest, live_links, plan_link
from rebuild_people_shortcuts import archive_folders, name_key
from tool_progress import ToolProgress


SCAN = PHOTO_PERSON_RENAME_PREFIX + "scan"
PERSON_TAG = "Xmp.iptcExt.PersonInImage"
IPTC_KEYWORDS = "Iptc.Application2.Keywords"
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
XMP_FIELDS = ("{http://purl.org/dc/elements/1.1/}subject", "{http://iptc.org/std/Iptc4xmpExt/2008-02-29/}PersonInImage")


def replace_labels(values, old, new):
    renamed = []
    added = False
    for name in values:
        if isinstance(name, str) and name_key(name) in {old, name_key(new)}:
            if not added:
                renamed.append(new)
                added = True
        else:
            renamed.append(name)
    return renamed


def label_updates(fields, keys, old, new):
    changes = {}
    for key in keys:
        values = fields.get(key, [])
        if isinstance(values, str):
            values = [values]
        if any(isinstance(name, str) and name_key(name) == old for name in values):
            replacement = replace_labels(values, old, new)
            if replacement != values:
                changes[key] = replacement
    return changes


def retag(data, path, previous, new, _protected, sidecar):
    old = name_key(previous[0])
    if sidecar is not None:
        document = ElementTree.fromstring(sidecar)
        changed = False
        for field in XMP_FIELDS:
            for group in document.findall(f".//{field}/{{{RDF}}}Bag"):
                labels = [node.text for node in group if node.text]
                if replacement := label_updates({"names": labels}, ("names",), old, new):
                    group.clear()
                    for name in replacement["names"]:
                        ElementTree.SubElement(group, f"{{{RDF}}}li").text = name
                    changed = True
        if changed:
            sidecar = ElementTree.tostring(document, encoding="utf-8", xml_declaration=True)
    if path.suffix.lower() not in EMBEDDED_KEYWORDS:
        return data, sidecar

    from pyexiv2 import ImageData

    with ImageData(data) as image:
        xmp = label_updates(image.read_xmp(), (XMP_SUBJECT, PERSON_TAG), old, new)
        iptc = label_updates(image.read_iptc(), (IPTC_KEYWORDS,), old, new)
        if not xmp and not iptc:
            return data, sidecar
        if xmp:
            image.modify_xmp(xmp)
        if iptc:
            image.modify_iptc(iptc)
        updated = image.get_bytes()
    with ImageData(updated) as image:
        for actual, expected in ((image.read_xmp(), xmp), (image.read_iptc(), iptc)):
            if any(actual.get(key) != value and [actual.get(key)] != value for key, value in expected.items()):
                raise ValueError("The corrected person tags could not be verified.")
    if capture_exif(updated) != capture_exif(data):
        raise ValueError("The photo's GPS or capture date could not be preserved.")
    return updated, sidecar


def archive_section(path, section):
    return (len(path.parents) >= 3 and path.parents[1].name == section
            and re.fullmatch(r"[0-9]{4}", path.parents[2].name))


class PersonRename:
    def __init__(self, store):
        self.store = store
        self.gallery = PhotoGallery(store)

    def queue(self, folder, old, new, *, merge=False):
        if not folder.strip():
            raise ValueError("Choose a folder with photos to update.")
        root = Path(folder.strip()).expanduser().resolve(strict=True)
        if not root.is_dir():
            raise ValueError("Choose an existing folder with photos to update.")
        old, new = person_alias(old), person_name(new)
        if old == new:
            raise ValueError("Enter a different corrected name.")
        now, run = time.time(), uuid4().hex
        result = {"root": str(root), "old": old, "new": new}
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT OR IGNORE INTO agents (id, kind, name, settings, enabled)
                VALUES (?, 'tools', 'Tools', '{}', 0)""", (TOOL_QUEUE_ID,))
            if db.execute("""SELECT 1 FROM jobs WHERE agent_id = ? AND item GLOB ?
                AND status IN ('queued', 'running') LIMIT 1""",
                (TOOL_QUEUE_ID, PHOTO_PERSON_RENAME_PREFIX + "*")).fetchone():
                return False
            self.gallery.correct_person_name(db, old, new, merge=merge)
            db.execute("""INSERT INTO jobs (id, agent_id, item, version, result, updated, discovered)
                VALUES (?, ?, ?, ?, ?, ?, ?)""", (run, TOOL_QUEUE_ID, SCAN, run, json.dumps(result), now, now))
        return True

    def status(self):
        with self.store.connect() as db:
            latest = db.execute("""SELECT * FROM jobs WHERE agent_id = ? AND item = ?
                ORDER BY discovered DESC, rowid DESC LIMIT 1""", (TOOL_QUEUE_ID, SCAN)).fetchone()
            if latest is None:
                return None, {}, []
            args = (TOOL_QUEUE_ID, latest["id"], SCAN)
            counts = dict(db.execute("""SELECT status, COUNT(*) FROM jobs WHERE agent_id = ?
                AND version = ? AND item != ? GROUP BY status""", args))
            failures = db.execute("""SELECT * FROM jobs WHERE agent_id = ? AND version = ? AND item != ?
                AND error IS NOT NULL ORDER BY updated DESC LIMIT 15""", args)
            return self.store.decode_job(latest), counts, [self.store.decode_job(row) for row in failures]

    def process(self, job):
        result = job["result"]
        if job["item"] == SCAN:
            return self.scan(job, result)
        apply(result, rewrite=retag)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""SELECT id, result FROM jobs WHERE json_extract(result, '$.outputs[0]') = ?""",
                              (result["path"],)).fetchall()
            for row in rows:
                recorded = json.loads(row["result"])
                old, new = name_key(result["previous"][0]), result["confirmed"]
                for field in ("tags", "descriptive_tags"):
                    recorded.update(label_updates(recorded, (field,), old, new))
                if "person_aliases" in recorded:
                    recorded["person_aliases"] = [name for name in recorded["person_aliases"] if name_key(name) != old]
                if recorded.get("embedded_sha256"):
                    recorded["embedded_sha256"] = result["relocation"]["sha256"]
                db.execute("UPDATE jobs SET result = ? WHERE id = ?", (json.dumps(recorded), row["id"]))
            self.store.transition(job["id"], "running", "done", result, connection=db)
        return "done", result

    def rename_folders(self, root, old, new, report):
        moves = 0
        for people, _ in archive_folders(root):
            year = people.parent
            target = people / new
            if not safe_path(target):
                report(target, "The corrected People folder points elsewhere.")
                continue
            old_names = {old}
            for source in list(person_folders(people)):
                if name_key(source.name) != name_key(old) or source.name == new:
                    continue
                old_names.add(source.name)
                try:
                    if not target.exists() or source == target:
                        source.rename(target)
                        moves += 1
                    else:
                        count, skipped = consolidate_people_links(
                            year.parent, new, [source.name], PHOTO_EXTENSIONS | {".xmp"}, year=year,
                        )
                        moves += bool(count or not source.exists())
                        if skipped or source.exists():
                            report(source, "Some People entries could not be merged or already have a different destination.")
                except (OSError, ValueError, RuntimeError) as error:
                    report(source, error)
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                rows = db.execute("""SELECT id, result FROM jobs
                    WHERE json_array_length(json_extract(result, '$.outputs')) > 0""").fetchall()
                for row in rows:
                    recorded = json.loads(row["result"])
                    if not Path(recorded["outputs"][0]).is_relative_to(year):
                        continue
                    paths = replace_people_paths(recorded["outputs"], year.parent, new, old_names)
                    if paths != recorded["outputs"]:
                        db.execute("UPDATE jobs SET result = ? WHERE id = ?",
                                   (json.dumps(recorded | {"outputs": paths}), row["id"]))
        return moves

    def scan(self, job, result):
        progress = ToolProgress(self.store, job)
        progress("Updating People folders")
        root = Path(result["root"])
        if not root.is_dir() or not safe_path(root):
            raise ValueError("The selected folder is unavailable.")
        errors, examples, examined = 0, [], 0

        def report(path, error):
            nonlocal errors
            errors += 1
            if len(examples) < 15:
                examples.append(f"{path} · {error}")

        moved = self.rename_folders(root, result["old"], result["new"], report)
        years = {people.parent for people, _ in archive_folders(root)}
        primaries = set()
        queued = []
        progress("Checking photo tags")
        for path in recursive_files(root, lambda error: report(error.filename or root, error)):
            if path.suffix.lower() not in PHOTO_EXTENSIONS or path.name.startswith("."):
                continue
            progress("Checking photo tags", examined, current=path.name)
            try:
                in_people = archive_section(path, "People")
                in_locations = archive_section(path, "Locations")
                if in_people and path.parents[2] not in years:
                    continue
                data, snapshot = read_candidate(root, path, recursive=True)
                identity = tuple(snapshot["identity"])
                if in_people and identity[1] and identity in primaries:
                    continue
                if in_locations and identity[1]:
                    primaries.add(identity)
                sidecar_path = path.with_suffix(".xmp")
                sidecar_hash = file_digest(sidecar_path)
                sidecar = sidecar_path.read_bytes() if sidecar_hash else None
                examined += 1
                tagged, metadata = retag(data, path, [result["old"]], result["new"], (), sidecar)
                if tagged == data and metadata == sidecar:
                    continue
                stat = path.stat()
                links = live_links(path, snapshot["identity"]) if in_locations else []
                links = [plan_link(link, path, path) for link in links if not link.get("digest")]
                plan = {"target": str(path), "links": links, "sha256": digest(tagged), "sidecar": sidecar_hash,
                        "metadata": metadata.decode("utf-8") if metadata != sidecar else None,
                        "previous": [result["old"]], "protected": [], "timestamps": [stat.st_atime_ns, stat.st_mtime_ns]}
                queued.append(snapshot | {"root": str(root), "previous": [result["old"]],
                                          "confirmed": result["new"], "relocation": plan})
            except (OSError, RuntimeError, ValueError, SyntaxError) as error:
                report(path, error)
        now = time.time()
        complete = result | {"photos": examined, "queued": len(queued), "moves": moved, "issues": errors,
                             "examples": examples}
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.executemany("""INSERT OR IGNORE INTO jobs (id, agent_id, item, version, result, updated, discovered)
                VALUES (?, ?, ?, ?, ?, ?, ?)""", ((uuid4().hex, TOOL_QUEUE_ID, PHOTO_PERSON_RENAME_PREFIX + item["path"],
                job["id"], json.dumps(item), now, now) for item in queued))
            self.store.transition(job["id"], "running", "done", complete, connection=db)
        return "done", complete
