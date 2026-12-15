"""Rebuild photo history from unambiguous source and archive filenames."""

from collections import defaultdict
import json
from pathlib import Path
import re
import time
from uuid import uuid4

from agent_store import PHOTO_HISTORY_IMPORT, TOOL_QUEUE_ID, photo_path_key, photo_version_key
from photo_agent import EXTENSIONS, MEDIA_EXTENSIONS, photo_settings, version
from photo_deletion import recursive_files
from photo_image import HEIF_EXTENSIONS
from photo_people import safe_path
from photo_videos import VIDEO_EXTENSIONS
from tool_progress import ToolProgress


MATCH = "photo-history:match:"
LEGACY_NAME = re.compile(r"(.+)--(?:[0-9a-f]{8}|[0-9a-f]{32})", re.IGNORECASE)


def expected_filename(path, *, truncated=False):
    extension = ".jpg" if path.suffix.lower() in HEIF_EXTENSIONS else path.suffix
    return ((path.stem[:60] if truncated else path.stem) + extension).casefold()


def organized_year(path):
    parents = path.parents
    suffix = path.suffix.lower()
    if len(parents) >= 3 and parents[1].name == "Locations" and suffix in EXTENSIONS:
        year = parents[2].name
    elif len(parents) >= 2 and parents[0].name == "Videos" and suffix in VIDEO_EXTENSIONS:
        year = parents[1].name
    else:
        return None
    return year if re.fullmatch(r"[0-9]{4}", year) else None


def snapshot(path):
    if not safe_path(path) or not path.is_file():
        raise ValueError("The file is no longer available at its scanned path.")
    return photo_version_key(version(path.stat()))


class PhotoHistoryImport:
    def __init__(self, store):
        self.store = store

    def latest(self):
        with self.store.connect() as db:
            row = db.execute("""SELECT * FROM jobs WHERE agent_id = ? AND item = ?
                ORDER BY discovered DESC, rowid DESC LIMIT 1""", (TOOL_QUEUE_ID, PHOTO_HISTORY_IMPORT)).fetchone()
            return self.store.decode_job(row) if row else None

    def queue(self, source, archive, year=None):
        paths = photo_settings(source, archive)
        if not Path(paths["output"]).is_dir():
            raise ValueError("Choose an existing organized photo archive.")
        if year and not re.fullmatch(r"[0-9]{4}", year):
            raise ValueError("Enter a four-digit archive year or leave it blank.")
        result = {"source": paths["source"], "archive": paths["output"], "year": year, "phase": "preview"}
        now, run = time.time(), uuid4().hex
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT OR IGNORE INTO agents (id, kind, name, settings, enabled)
                VALUES (?, 'tools', 'Tools', '{}', 0)""", (TOOL_QUEUE_ID,))
            if db.execute("""SELECT 1 FROM jobs WHERE agent_id = ? AND item = ?
                AND status IN ('queued', 'running')""", (TOOL_QUEUE_ID, PHOTO_HISTORY_IMPORT)).fetchone():
                return False
            db.execute("""INSERT INTO jobs (id, agent_id, item, version, result, updated, discovered)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (run, TOOL_QUEUE_ID, PHOTO_HISTORY_IMPORT, run, json.dumps(result), now, now))
        return True

    def matches(self, run, *, limit=50):
        with self.store.connect() as db:
            rows = db.execute("""SELECT result FROM jobs WHERE agent_id = ? AND version = ?
                AND item GLOB ? ORDER BY item LIMIT ?""", (TOOL_QUEUE_ID, run, MATCH + "*", limit))
            return [json.loads(row["result"]) for row in rows]

    def approve(self, run):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT id, status, result FROM jobs WHERE agent_id = ? AND item = ?
                ORDER BY discovered DESC, rowid DESC LIMIT 1""", (TOOL_QUEUE_ID, PHOTO_HISTORY_IMPORT)).fetchone()
            if not row or row["id"] != run or row["status"] != "done":
                return False
            result = json.loads(row["result"])
            if result["phase"] != "preview" or not result["matched"]:
                return False
            return self.store.transition(run, "done", "queued", result | {"phase": "import"}, connection=db)

    def process(self, job):
        if job["result"]["phase"] == "preview":
            return self.preview(job)
        return self.restore(job)

    def preview(self, job):
        result = job["result"]
        source, archive = Path(result["source"]), Path(result["archive"])
        if any(not safe_path(path) or not path.is_dir() for path in (source, archive)):
            raise ValueError("The selected source or archive is unavailable.")
        progress = ToolProgress(self.store, job)
        errors = []
        sources, exact, legacy = {}, defaultdict(list), defaultdict(list)
        progress("Listing source filenames")
        for path in recursive_files(source, lambda error: errors.append(str(error))):
            if path.suffix.lower() not in MEDIA_EXTENSIONS or path.is_symlink():
                continue
            try:
                sources[path] = snapshot(path)
            except (OSError, ValueError) as error:
                errors.append(f"{path.name} · {error}")
                continue
            exact[expected_filename(path)].append(path)
            legacy[expected_filename(path, truncated=True)].append(path)
            progress("Listing source filenames", len(sources), current=path.name)
        progress("Checking archive filenames")
        targets, target_versions = defaultdict(list), {}
        for path in recursive_files(archive, lambda error: errors.append(str(error))):
            year = organized_year(path)
            if year is None or (result["year"] and result["year"] != year) or path.is_symlink():
                continue
            try:
                target_versions[path] = snapshot(path)
            except (OSError, ValueError) as error:
                errors.append(f"{path.name} · {error}")
                continue
            candidates = exact.get(path.name.casefold(), ())
            if not candidates and (old := LEGACY_NAME.fullmatch(path.stem)):
                candidates = legacy.get((old[1] + path.suffix).casefold(), ())
            for candidate in candidates:
                targets[candidate].append((path, len(candidates)))
            progress("Checking archive filenames", len(target_versions), current=path.name)

        known = self.store.photo_history(archive, source)
        matches, ambiguous, already = [], 0, 0
        for path, revision in sources.items():
            if (photo_path_key(path), revision) in known:
                already += 1
                continue
            choices = targets.get(path, ())
            if len(choices) == 1 and choices[0][1] == 1:
                destination = choices[0][0]
                matches.append({"source": str(path), "source_version": revision, "destination": str(destination),
                                "destination_version": target_versions[destination]})
            elif choices:
                ambiguous += 1

        now = time.time()
        completed = result | {"matched": len(matches), "already": already, "ambiguous": ambiguous,
                              "unmatched": len(sources) - already - len(matches) - ambiguous,
                              "issues": len(errors), "examples": errors[:10]}
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.executemany("""INSERT OR IGNORE INTO jobs (id, agent_id, item, version, status, result, updated, discovered)
                VALUES (?, ?, ?, ?, 'history_match', ?, ?, ?)""",
                ((uuid4().hex, TOOL_QUEUE_ID, MATCH + match["source"], job["id"], json.dumps(match), now, now)
                 for match in matches))
            self.store.transition(job["id"], "running", "done", completed, connection=db)
        return "done", completed

    def restore(self, job):
        result = job["result"]
        archive = photo_path_key(result["archive"])
        progress = ToolProgress(self.store, job)
        matches = self.matches(job["id"], limit=-1)
        records, changed = [], 0
        for index, match in enumerate(matches):
            source, destination = Path(match["source"]), Path(match["destination"])
            progress("Verifying previewed matches", index, len(matches), source.name)
            try:
                unchanged = (snapshot(source) == match["source_version"]
                             and snapshot(destination) == match["destination_version"])
            except (OSError, ValueError):
                unchanged = False
            if unchanged:
                records.append((archive, photo_path_key(source), match["source_version"], None, str(destination)))
            else:
                changed += 1
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            inserted = db.executemany("INSERT OR IGNORE INTO processed_photo_files VALUES (?, ?, ?, ?, ?)",
                                      records).rowcount
            self.store.clear_recorded_photo_jobs(connection=db)
            completed = result | {"phase": "done", "imported": inserted, "changed": changed}
            self.store.transition(job["id"], "running", "done", completed, connection=db)
        return "done", completed
