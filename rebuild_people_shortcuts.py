"""Rebuild local Windows People shortcuts from a synced photo archive."""

import argparse
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import time
import unicodedata
from uuid import uuid4
from xml.etree import ElementTree

from agent_store import PHOTO_SHORTCUT_REBUILD, TOOL_QUEUE_ID
from photo_agent import EMBEDDED_KEYWORDS, EXTENSIONS, XMP_SUBJECT
from photo_faces import atomic_write
from photo_image import HEIF_EXTENSIONS
from photo_locations import location_keywords
from photo_people import direct_files, file_identity, identical_photo, person_folders, photo_copies, safe_path, year_folders
from photo_shortcuts import (
    SHORTCUT_EXTENSIONS, local_shortcut, read_relative_link, relative_target, shortcut_paths,
    shortcut_relative, shortcut_target,
)


IMAGES = EXTENSIONS | HEIF_EXTENSIONS
PERSON_TAG = "Xmp.iptcExt.PersonInImage"
XMP_KEYWORDS = ".//{http://purl.org/dc/elements/1.1/}subject//{http://www.w3.org/1999/02/22-rdf-syntax-ns#}li"


def name_key(name):
    return unicodedata.normalize("NFC", name.strip()).casefold()


def archive_folders(root):
    if not safe_path(root) or not root.is_dir():
        raise ValueError("Choose an existing photo archive or year folder.")
    if re.fullmatch(r"[0-9]{4}", root.name):
        people, locations = root / "People", root / "Locations"
        if all(safe_path(path) and path.is_dir() for path in (people, locations)):
            return [(people, locations)]
    return sorted(year_folders(root))


def photo_names(path):
    from pyexiv2 import Image

    sidecar = path.with_suffix(".xmp")
    if path.suffix.lower() not in EMBEDDED_KEYWORDS and safe_path(sidecar) and sidecar.is_file():
        names = [node.text for node in ElementTree.parse(sidecar).getroot().findall(XMP_KEYWORDS)]
        people = []
    elif path.suffix.lower() == ".bmp":
        return set()
    else:
        with Image(str(path)) as image:
            xmp = image.read_xmp()
        names = xmp.get(XMP_SUBJECT, [])
        people = xmp.get(PERSON_TAG, [])
    if isinstance(names, str):
        names = [names]
    if isinstance(people, str):
        people = [people]
    excluded = {name_key(name) for name in (*location_keywords(path.parent.name), path.parent.name, "People", "Location", "Locations")}
    return ({name_key(name) for name in names if isinstance(name, str)} - excluded) | {
        name_key(name) for name in people if isinstance(name, str)
    }


def publish_shortcut(path, primary):
    from pywintypes import com_error

    if not safe_path(path) or not safe_path(primary) or not primary.is_file():
        raise ValueError("The shortcut or photo points outside the archive.")
    if path.exists() and shortcut_target(path) != primary:
        raise ValueError(f"A different entry already uses {path.name}.")
    try:
        data = local_shortcut(primary, path.parent)
    except com_error as error:
        raise OSError(f"Windows could not create the shortcut: {error}") from error
    if read_relative_link(data) != relative_target(primary, path.parent):
        raise ValueError("Windows did not create the expected relative path.")
    if path.exists():
        existing = path.read_bytes()
        if existing == data:
            return "current"
        if shortcut_target(path) != primary:
            raise ValueError(f"The shortcut changed before it could be refreshed: {path.name}")
        atomic_write(path, data)
        status = "refreshed"
    else:
        # Publish without overwriting a shortcut created while this run was preparing it.
        with NamedTemporaryFile(dir=path.parent, suffix=".lnk", delete=False) as temporary:
            temporary.write(data)
            staged = Path(temporary.name)
        try:
            staged.rename(path)
        finally:
            staged.unlink(missing_ok=True)
        status = "created"
    if shortcut_target(path) != primary:
        raise ValueError(f"Could not verify the local shortcut {path.name}.")
    return status


def rebuild(root, *, progress=None):
    if os.name != "nt":
        raise ValueError("Run shortcut rebuilding on the Windows computer that needs the shortcuts.")
    pairs = archive_folders(root)
    if not pairs:
        raise ValueError("No year folders with both People and Locations were found.")
    stats = dict.fromkeys(("photos", "matched", "people", "created", "refreshed", "current", "issues"), 0)
    examples = []

    def report(path, error):
        stats["issues"] += 1
        if len(examples) < 20:
            examples.append(f"{path.relative_to(root)} · {error}")

    for people, locations in pairs:
        reading = f"Matching photos in {people.parent.name}"
        if progress:
            progress(f"Indexing {people.parent.name} People folders")
        folders = sorted(person_folders(people))
        photos = sorted(photo_copies(locations, IMAGES))
        stats["people"] += len(folders)
        stats["photos"] += len(photos)
        if not folders:
            continue
        photo_set = set(photos)
        by_identity = defaultdict(list)
        by_filename = defaultdict(list)
        by_name = defaultdict(list)
        matches = defaultdict(set)
        existing = defaultdict(list)
        for photo in photos:
            by_filename[photo.name.casefold()].append(photo)
            key = file_identity(photo)
            if key[1]:
                by_identity[key].append(photo)
        for folder in folders:
            by_name[name_key(folder.name)].append(folder)
            for entry in direct_files(folder, SHORTCUT_EXTENSIONS | IMAGES):
                try:
                    if entry.suffix.lower() in SHORTCUT_EXTENSIONS:
                        target = shortcut_target(entry)
                        if target in photo_set:
                            matches[folder].add(target)
                            if entry.suffix.lower() == ".lnk":
                                existing[folder, target].append(entry)
                        elif entry.suffix.lower() == ".url" and shortcut_relative(entry) is not None:
                            report(entry, "The photo referenced by this OneDrive shortcut was unavailable.")
                    else:
                        copies = by_identity.get(file_identity(entry), ())
                        if not copies:
                            copies = [photo for photo in by_filename.get(entry.name.casefold(), ())
                                      if identical_photo(entry, photo)]
                        if len(copies) == 1:
                            matches[folder].add(copies[0])
                except (OSError, RuntimeError, ValueError) as error:
                    report(entry, error)
        for index, photo in enumerate(photos):
            if progress:
                progress(reading, index, len(photos), photo.name)
            try:
                for name in photo_names(photo):
                    folders_with_name = by_name.get(name, ())
                    if len(folders_with_name) == 1:
                        matches[folders_with_name[0]].add(photo)
            except (OSError, RuntimeError, ValueError, ElementTree.ParseError) as error:
                report(photo, error)
        stats["matched"] += len({photo for targets in matches.values() for photo in targets})
        total_links = sum(len(existing.get((folder, photo), ())) or 1
                          for folder, matched in matches.items() for photo in matched)
        writing = f"Rebuilding {people.parent.name} shortcuts"
        completed = 0
        for folder, matched in sorted(matches.items()):
            for photo in sorted(matched):
                paths = existing.get((folder, photo))
                if not paths:
                    local, _ = shortcut_paths(photo, folder)
                    if local.exists() and shortcut_target(local) != photo:
                        suffix = hashlib.sha256(relative_target(photo, folder).encode("utf-8")).hexdigest()[:12]
                        local = folder / f"{photo.stem[:60]}--{suffix}{photo.suffix}.lnk"
                    paths = [local]
                for local in paths:
                    if progress:
                        progress(writing, completed, total_links, local.name)
                    try:
                        stats[publish_shortcut(local, photo)] += 1
                    except (OSError, RuntimeError, ValueError) as error:
                        report(local, error)
                    completed += 1
    return stats | {"examples": examples}


def summary(result):
    return (f"{result['matched']} of {result['photos']} photos matched · {result['people']} People folders · "
            f"{result['created']} shortcuts created · {result['refreshed']} refreshed · {result['current']} already current")


def queue_rebuild(store, folder):
    if not folder.strip():
        raise ValueError("Choose the local archive or a year folder.")
    root = Path(folder.strip()).expanduser().resolve(strict=True)
    if not archive_folders(root):
        raise ValueError("No year folders with both People and Locations were found.")
    run = uuid4().hex
    now = time.time()
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""INSERT OR IGNORE INTO agents (id, kind, name, settings, enabled)
            VALUES (?, 'tools', 'Tools', '{}', 0)""", (TOOL_QUEUE_ID,))
        if db.execute("""SELECT 1 FROM jobs WHERE agent_id = ? AND item = ?
            AND status IN ('queued', 'running') LIMIT 1""", (TOOL_QUEUE_ID, PHOTO_SHORTCUT_REBUILD)).fetchone():
            return False
        db.execute("""INSERT INTO jobs (id, agent_id, item, version, result, updated, discovered)
            VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (run, TOOL_QUEUE_ID, PHOTO_SHORTCUT_REBUILD, run, json.dumps({"root": str(root)}), now, now))
    return True


def latest_rebuild(store):
    with store.connect() as db:
        row = db.execute("""SELECT * FROM jobs WHERE agent_id = ? AND item = ?
            ORDER BY discovered DESC, rowid DESC LIMIT 1""", (TOOL_QUEUE_ID, PHOTO_SHORTCUT_REBUILD)).fetchone()
    return store.decode_job(row) if row is not None else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="Local path to the photo archive or one year")
    args = parser.parse_args()
    try:
        result = rebuild(args.folder.expanduser().resolve(strict=True))
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(summary(result))
    if result["issues"]:
        print(f"{result['issues']} entries could not be checked or rebuilt.")
        for example in result["examples"]:
            print(example)
    return 1 if result["issues"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
