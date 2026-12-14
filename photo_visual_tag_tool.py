"""Run the local visual tagger over a folder on demand."""

import json
from pathlib import Path
import time
from uuid import uuid4

from agent_store import PHOTO_VISUAL_TAG_PREFIX, TOOL_QUEUE_ID
from photo_agent import EMBEDDED_KEYWORDS, embed_keywords
from photo_deletion import read_candidate, recursive_files
from photo_image import capture_exif
from photo_people import safe_path
from photo_person_rename import archive_section
from photo_relocation import apply, digest, file_digest, live_links, plan_link
from photo_subjects import suggest_visual_tags
from tool_progress import ToolProgress


SCAN = PHOTO_VISUAL_TAG_PREFIX + "scan"


def rewrite(data, _path, tags, _confirmed, _protected, sidecar):
    return embed_keywords(data, tags) if tags else data, sidecar


class VisualTagTool:
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS photo_visual_tagged (
                path TEXT NOT NULL, model TEXT NOT NULL, sha256 TEXT NOT NULL, PRIMARY KEY(path, model)
            )""")

    def queue(self, folder, model, *, recheck=False):
        if not folder.strip():
            raise ValueError("Choose a folder with photos to tag.")
        model = model.strip()
        if not model:
            raise ValueError("Enter a local Ollama vision model.")
        root = Path(folder.strip()).expanduser().resolve(strict=True)
        if not root.is_dir():
            raise ValueError("Choose an existing folder.")
        run, now = uuid4().hex, time.time()
        result = {"root": str(root), "model": model, "recheck": recheck}
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT OR IGNORE INTO agents (id, kind, name, settings, enabled)
                VALUES (?, 'tools', 'Tools', '{}', 0)""", (TOOL_QUEUE_ID,))
            if db.execute("""SELECT 1 FROM jobs WHERE agent_id = ? AND item GLOB ?
                AND status IN ('queued', 'running') LIMIT 1""", (TOOL_QUEUE_ID, PHOTO_VISUAL_TAG_PREFIX + "*")).fetchone():
                return False
            db.execute("""INSERT INTO jobs (id, agent_id, item, version, result, updated, discovered)
                VALUES (?, ?, ?, ?, ?, ?, ?)""", (run, TOOL_QUEUE_ID, SCAN, run, json.dumps(result), now, now))
        return True

    def latest(self):
        with self.store.connect() as db:
            row = db.execute("""SELECT * FROM jobs WHERE agent_id = ? AND item = ?
                ORDER BY discovered DESC, rowid DESC LIMIT 1""", (TOOL_QUEUE_ID, SCAN)).fetchone()
            return self.store.decode_job(row) if row else None

    def issues(self, run):
        with self.store.connect() as db:
            rows = db.execute("""SELECT * FROM jobs WHERE agent_id = ? AND version = ? AND item != ?
                AND (status = 'failed' OR (status = 'skipped' AND json_extract(result, '$.note') IS NOT NULL))
                ORDER BY (status = 'failed') DESC, updated DESC LIMIT 20""", (TOOL_QUEUE_ID, run, SCAN))
            return [self.store.decode_job(row) for row in rows]

    def process(self, job):
        result = job["result"]
        progress = ToolProgress(self.store, job)
        if job["item"] == SCAN:
            return self.scan(job, result, progress)
        path = Path(result["path"])
        if "relocation" not in result:
            progress("Generating visual tags", current=path.name)
            return self.analyze(path, result)
        progress("Verifying and saving metadata", current=path.name)
        plan = result["relocation"]
        if (plan["sha256"] != result["digest"] and file_digest(path) == result["digest"]
                and path.stat().st_nlink != plan["link_count"]):
            raise ValueError("The photo’s hard links changed while it was being tagged.")
        apply(result, rewrite=rewrite)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            checksum = result["relocation"]["sha256"]
            db.execute("""INSERT INTO photo_visual_tagged VALUES (?, ?, ?)
                ON CONFLICT(path, model) DO UPDATE SET sha256 = excluded.sha256""",
                (str(path), result["model"], checksum))
            rows = db.execute("SELECT id, result FROM jobs WHERE json_extract(result, '$.outputs[0]') = ?",
                              (str(path),)).fetchall()
            for row in rows:
                recorded = json.loads(row["result"])
                if recorded.get("embedded_sha256"):
                    recorded["embedded_sha256"] = checksum
                recorded["descriptive_tags"] = list(dict.fromkeys([*recorded.get("descriptive_tags", ()), *result["tags"]]))
                db.execute("UPDATE jobs SET result = ? WHERE id = ?", (json.dumps(recorded), row["id"]))
            self.store.transition(job["id"], "running", "done", result, connection=db)
        return "done", result

    def scan(self, job, result, progress):
        root = Path(result["root"])
        if not root.is_dir() or not safe_path(root):
            raise ValueError("The selected folder is unavailable.")
        paths, errors = [], []
        progress("Finding supported photos")
        for path in recursive_files(root, lambda error: errors.append(str(error))):
            if (path.suffix.lower() in EMBEDDED_KEYWORDS and not path.is_symlink()
                    and not archive_section(path, "People")):
                paths.append(path)
                progress("Finding supported photos", len(paths), current=path.name)
        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.executemany("""INSERT OR IGNORE INTO jobs (id, agent_id, item, version, result, updated, discovered)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                ((uuid4().hex, TOOL_QUEUE_ID, PHOTO_VISUAL_TAG_PREFIX + str(path), job["id"],
                  json.dumps(result | {"path": str(path)}), now, now) for path in paths))
            completed = result | {"total": len(paths), "issues": len(errors), "examples": errors[:10]}
            self.store.transition(job["id"], "running", "done", completed, connection=db)
        return "done", completed

    def analyze(self, path, result):
        data, snapshot = read_candidate(Path(result["root"]), path, recursive=True)
        with self.store.connect() as db:
            previous = db.execute("SELECT sha256 FROM photo_visual_tagged WHERE path = ? AND model = ?",
                                  (str(path), result["model"])).fetchone()
        if not result["recheck"] and previous and previous["sha256"] == snapshot["digest"]:
            return "skipped", result
        stat = path.stat()
        hardlinks = []
        if stat.st_nlink > 1:
            if archive_section(path, "Locations"):
                hardlinks = [link for link in live_links(path, snapshot["identity"])
                             if not link.get("digest") and not link.get("sidecar")]
            if len(hardlinks) + 1 != stat.st_nlink:
                return "skipped", result | {"note": "The photo has hard links outside its organized People folders."}
        tags = suggest_visual_tags(data, result["model"])
        tagged, _ = rewrite(data, path, tags, None, (), None)
        if capture_exif(tagged) != capture_exif(data):
            raise ValueError("Could not preserve the photo’s GPS or capture date.")
        plan = {"target": str(path), "links": [plan_link(link, path, path) for link in hardlinks],
                "sha256": digest(tagged), "sidecar": None, "metadata": None, "previous": tags,
                "protected": [], "link_count": stat.st_nlink, "timestamps": [stat.st_atime_ns, stat.st_mtime_ns]}
        return "queued", result | snapshot | {"confirmed": "", "tags": tags, "relocation": plan}
