"""Consolidate People hard links while preserving their Locations copies."""

from pathlib import Path
import hashlib
import re

from photo_faces import atomic_write
from photo_shortcuts import SHORTCUT_EXTENSIONS, shortcut_target, web_photo_url, write_shortcuts


def safe_path(path):
    return not path.is_symlink() and path.resolve() == path


def direct_files(directory, extensions):
    return (entry for entry in directory.iterdir()
            if entry.suffix.lower() in extensions and safe_path(entry) and entry.is_file())


def year_folders(root):
    if not safe_path(root):
        raise ValueError("The output folder points to a different location.")
    if root.is_dir():
        for year in root.iterdir():
            if re.fullmatch(r"[0-9]{4}", year.name) and safe_path(year):
                people, locations = year / "People", year / "Locations"
                if all(safe_path(path) and path.is_dir() for path in (people, locations)):
                    yield people, locations


def person_folders(people):
    return (folder for folder in people.iterdir() if safe_path(folder) and folder.is_dir())


def photo_copies(locations, extensions):
    for place in person_folders(locations):
        yield from direct_files(place, extensions)


def consolidate_people_links(root, preferred, old_names, extensions, *, year=None):
    moved = 0
    skipped = 0
    for people, locations in year_folders(root):
        if year is not None and people.parent != year:
            continue
        target = people / preferred
        if not safe_path(target):
            raise ValueError(f"The preferred People folder points elsewhere: {target}")
        folders = [people / name for name in old_names if people / name != target]
        folders = [folder for folder in folders if safe_path(folder) and folder.is_dir()]
        if not folders:
            continue
        copies = {}
        for copy in photo_copies(locations, extensions):
            identity = file_identity(copy)
            if identity[1]:
                copies.setdefault(identity, copy)
        for folder in folders:
            for link in direct_files(folder, SHORTCUT_EXTENSIONS):
                copy = shortcut_target(link)
                dest = target / link.name
                if copy is None or not safe_path(dest) or (dest.exists() and shortcut_target(dest) != copy):
                    skipped += 1
                    continue
                target.mkdir(exist_ok=True)
                if not dest.exists():
                    atomic_write(dest, link.read_bytes())
                if shortcut_target(dest) == copy and shortcut_target(link) == copy:
                    link.unlink()
                    moved += 1
            for link in direct_files(folder, extensions):
                copy = copies.get(file_identity(link))
                if copy is None or not link.samefile(copy):
                    skipped += 1
                    continue
                dest = target / link.name
                if not safe_path(dest) or (dest.exists() and not dest.samefile(copy)):
                    skipped += 1
                    continue
                target.mkdir(exist_ok=True)
                if not dest.exists():
                    dest.hardlink_to(copy)
                if safe_path(link) and safe_path(dest) and link.samefile(dest) and copy.samefile(dest):
                    link.unlink()
                    moved += 1
                else:
                    skipped += 1
            if safe_path(folder) and not any(folder.iterdir()):
                folder.rmdir()
    return moved, skipped


def file_identity(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino


def identical_photo(first, second):
    if first.samefile(second):
        return True
    if first.stat().st_size != second.stat().st_size:
        return False
    with first.open("rb") as left, second.open("rb") as right:
        return hashlib.file_digest(left, "sha256").digest() == hashlib.file_digest(right, "sha256").digest()


def replace_photo_link(link, copy, url):
    paths = write_shortcuts(copy, link.parent, url)
    if len(paths) != 2 or not all(shortcut_target(path) == copy for path in paths):
        raise ValueError(f"Could not verify both shortcuts for {copy.name}.")
    if link.suffix.lower() not in SHORTCUT_EXTENSIONS and link.exists():
        if not safe_path(link) or not identical_photo(link, copy):
            raise ValueError(f"A People photo changed before replacement: {link.name}")
        if link.suffix.lower() == ".bmp":
            sidecar, original_sidecar = link.with_suffix(".xmp"), copy.with_suffix(".xmp")
            if (safe_path(sidecar) and sidecar.is_file() and safe_path(original_sidecar)
                    and original_sidecar.is_file() and sidecar.samefile(original_sidecar)):
                sidecar.unlink()
        link.unlink()
    return paths


def convert_people_links(root, extensions):
    converted = pending = unmatched = 0
    for people, locations in year_folders(root):
        by_identity = {}
        by_name = {}
        for copy in photo_copies(locations, extensions):
            identity = file_identity(copy)
            if identity[1]:
                by_identity.setdefault(identity, copy)
            by_name.setdefault(copy.name.casefold(), []).append(copy)
        urls = {}
        for folder in person_folders(people):
            for entry in list(direct_files(folder, extensions | {".lnk"})):
                if entry.suffix.lower() == ".lnk":
                    copy = shortcut_target(entry)
                    if copy is None:
                        continue
                    legacy = folder / copy.name
                    if legacy.exists():
                        continue  # Process the older photo entry instead.
                else:
                    copy = by_identity.get(file_identity(entry))
                    if copy is None:
                        matches = by_name.get(entry.name.casefold(), ())
                        if len(matches) == 1 and identical_photo(entry, matches[0]):
                            copy = matches[0]
                    if copy is None:
                        unmatched += 1
                        continue
                if copy not in urls:
                    urls[copy] = web_photo_url(copy)
                if not urls[copy]:
                    pending += 1
                    continue
                replace_photo_link(entry, copy, urls[copy])
                converted += 1
    return converted, pending, unmatched


def replace_people_paths(outputs, root, preferred, old_names):
    if not outputs:
        return outputs
    primary = Path(outputs[0])
    if not primary.is_relative_to(root) or not safe_path(primary) or not primary.is_file():
        return outputs
    mapped = []
    for value in outputs:
        path = Path(value)
        if path.is_relative_to(root):
            parts = path.relative_to(root).parts
            if len(parts) == 4 and parts[1] == "People" and parts[2] in old_names:
                candidate = root / parts[0] / "People" / preferred / parts[3]
                if safe_path(candidate) and candidate.is_file() and (
                    shortcut_target(candidate) == primary if candidate.suffix.lower() in SHORTCUT_EXTENSIONS
                    else candidate.samefile(primary)
                ):
                    value = str(candidate)
        mapped.append(value)
    return list(dict.fromkeys(mapped))
