"""Persistent settings, jobs, reviews, and results shared by local agents."""

from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import sqlite3
import time
import unicodedata
from uuid import uuid4

from file_lock import acquire_file_lock

DATA_DIR = Path(__file__).resolve().parent / "agent_data"
WORKER_LOCK_NAME = "worker.lock"
MAX_ATTEMPTS = 3
PHOTO_DELETION_PREFIX = "photo-deletion:"
PHOTO_LOCATION_REVIEW_PREFIX = "photo-location-review:"
PHOTO_PEOPLE_SYNC = "photo-people:sync"
PHOTO_SHORTCUT_SYNC = "photo-shortcuts:sync"
PHOTO_SHORTCUT_REBUILD = "photo-shortcuts:rebuild-local"
PHOTO_PERSON_RENAME_PREFIX = "photo-person-rename:"
PHOTO_PEOPLE_BACKFILL_PREFIX = "photo-people-backfill:"
PHOTO_VISUAL_TAG_PREFIX = "photo-visual-tags:"
PHOTO_HISTORY_IMPORT = "photo-history:preview"
TOOL_QUEUE_ID = "local-tools"


def agent_name_key(name):
    return unicodedata.normalize("NFC", name.strip()).casefold()


def photo_path_key(path):
    return os.path.normcase(os.path.normpath(path))


def photo_version_key(version):
    # OneDrive can change ctime when a file hydrates or becomes cloud-only.
    return version.rsplit(":", 1)[0]


class AgentStore:
    def __init__(self, path=None):
        self.path = Path(path) if path is not None else DATA_DIR / "agents.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS agents (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    name TEXT NOT NULL,
                    settings TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    error TEXT
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL REFERENCES agents(id),
                    item TEXT NOT NULL,
                    version TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    result TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    available REAL NOT NULL DEFAULT 0,
                    updated REAL NOT NULL,
                    discovered REAL NOT NULL DEFAULT 0,
                    error TEXT,
                    UNIQUE (agent_id, item, version)
                );
                CREATE INDEX IF NOT EXISTS jobs_agent_status ON jobs (agent_id, status, updated);
                CREATE INDEX IF NOT EXISTS jobs_ready ON jobs (status, available);
            """)
            self._migrate_photo_history(db)
            if "discovered" not in {column[1] for column in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("BEGIN IMMEDIATE")
                if "discovered" not in {column[1] for column in db.execute("PRAGMA table_info(jobs)")}:
                    db.execute("ALTER TABLE jobs ADD COLUMN discovered REAL NOT NULL DEFAULT 0")

    @staticmethod
    def _migrate_photo_history(db):
        exists = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'processed_photo_files'"
        if db.execute(exists).fetchone():
            return
        db.execute("BEGIN IMMEDIATE")
        if not db.execute(exists).fetchone():
            db.execute("""CREATE TABLE processed_photo_files (
                archive TEXT NOT NULL,
                source TEXT NOT NULL,
                source_version TEXT NOT NULL,
                source_hash TEXT,
                destination TEXT NOT NULL,
                PRIMARY KEY (archive, source, source_version)
            )""")
            db.execute("""CREATE INDEX processed_photo_digest
                ON processed_photo_files(archive, source, source_hash)""")
            rows = db.execute("""SELECT json_extract(agents.settings, '$.output'), jobs.item, jobs.version,
                       json_extract(jobs.result, '$.sha256'), json_extract(jobs.result, '$.outputs[0]')
                FROM jobs JOIN agents ON agents.id = jobs.agent_id
                WHERE agents.kind = 'photo' AND (jobs.status = 'done'
                    OR json_extract(jobs.result, '$.recycle_pending') = 1)
                  AND json_type(jobs.result, '$.sha256') = 'text'
                  AND json_type(jobs.result, '$.outputs[0]') = 'text'""").fetchall()
            db.executemany("INSERT OR IGNORE INTO processed_photo_files VALUES (?, ?, ?, ?, ?)",
                           ((photo_path_key(archive), photo_path_key(source), photo_version_key(version), digest, output)
                            for archive, source, version, digest, output in rows if archive))
        db.commit()

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def create_agent(self, kind, name, settings):
        name = name.strip()
        if not name:
            raise ValueError("Enter an agent name.")
        name_key = agent_name_key(name)
        agent_id = uuid4().hex
        with self.connect() as db:
            # Serialize the name check and insert even when two sessions submit together.
            db.execute("BEGIN IMMEDIATE")
            for existing, in db.execute("SELECT name FROM agents WHERE id != ?", (TOOL_QUEUE_ID,)):
                if agent_name_key(existing) == name_key:
                    raise ValueError(f'An agent named “{existing}” already exists. Choose a different name.')
            db.execute(
                "INSERT INTO agents (id, kind, name, settings) VALUES (?, ?, ?, ?)",
                (agent_id, kind, name, json.dumps(settings)),
            )
        return agent_id

    def agents(self):
        with self.connect() as db:
            return [
                dict(row) | {"settings": json.loads(row["settings"])}
                for row in db.execute("SELECT * FROM agents WHERE id != ? ORDER BY name, id", (TOOL_QUEUE_ID,))
            ]

    def get_agent(self, agent_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
            return dict(row) | {"settings": json.loads(row["settings"])}

    @property
    def worker_lock(self):
        return self.path.with_name(WORKER_LOCK_NAME)

    def worker_running(self):
        try:
            with self.worker_lock.open("r+b") as lock:
                acquire_file_lock(lock, blocking=False)
        except BlockingIOError:
            return True
        except FileNotFoundError:
            return False
        except OSError:
            return None
        return False

    def agent_statuses(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute("""
                SELECT a.id, a.name, a.kind, a.enabled, a.error,
                    COUNT(CASE WHEN j.status = 'queued' THEN 1 END) AS queued,
                    COUNT(CASE WHEN j.status = 'running' THEN 1 END) AS running,
                    COUNT(CASE WHEN j.status = 'review' THEN 1 END) AS review,
                    COUNT(CASE WHEN j.status = 'failed' THEN 1 END) AS failed,
                    (SELECT error FROM jobs WHERE agent_id = a.id AND error IS NOT NULL AND item NOT GLOB ?
                     ORDER BY updated DESC LIMIT 1) AS job_error
                FROM agents a LEFT JOIN jobs j ON j.agent_id = a.id
                    AND j.status IN ('queued', 'running', 'review', 'failed') AND j.item NOT GLOB ?
                WHERE a.id != ? GROUP BY a.id ORDER BY a.name, a.id
            """, (PHOTO_DELETION_PREFIX + "*", PHOTO_DELETION_PREFIX + "*", TOOL_QUEUE_ID))]

    def set_enabled(self, agent_id, enabled):
        with self.connect() as db:
            db.execute("UPDATE agents SET enabled = ? WHERE id = ?", (enabled, agent_id))

    def update_agent(self, agent_id, enabled, settings):
        with self.connect() as db:
            db.execute(
                "UPDATE agents SET enabled = ?, settings = ? WHERE id = ?",
                (enabled, json.dumps(settings), agent_id),
            )

    def set_error(self, agent_id, error):
        with self.connect() as db:
            db.execute("UPDATE agents SET error = ? WHERE id = ? AND error IS NOT ?", (
                error, agent_id, error,
            ))

    def delete_agent(self, agent_id):
        """Remove an agent and its local data, returning False while a job is running."""
        with self.connect() as db:
            photo_agent = db.execute("SELECT 1 FROM agents WHERE id = ? AND kind = 'photo'", (agent_id,)).fetchone()
        if photo_agent:
            # Migrate any old per-agent records before removing them.
            from photo_agent import PhotoGallery

            PhotoGallery(self)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._has_running_job(db, agent_id):
                return False
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            # Older databases may never have initialized some agent types' tables.
            for table in (
                "jobs", "photo_references", "photo_people", "photo_gallery_state", "photo_places", "mail_accounts", "daily_checks",
            ):
                if table in tables:
                    db.execute(f"DELETE FROM {table} WHERE agent_id = ?", (agent_id,))
            db.execute("DELETE FROM agents WHERE id = ?", (agent_id,))
        return True

    def enqueue(self, agent_id, items):
        now = time.time()
        with self.connect() as db:
            db.executemany(
                """INSERT INTO jobs (id, agent_id, item, version, updated, discovered)
                   SELECT ?, a.id, ?, ?, ?, COALESCE((
                       SELECT MIN(discovered) FROM jobs WHERE agent_id = a.id AND item = ?
                   ), ?) FROM agents a WHERE a.id = ?
                   ON CONFLICT (agent_id, item, version) DO NOTHING""",
                ((uuid4().hex, item, version, now, item, now, agent_id) for item, version in items),
            )

    def recover(self):
        """Requeue interrupted work after acquiring the singleton worker lock."""
        with self.connect() as db:
            db.execute("UPDATE jobs SET status = 'queued', available = 0 WHERE status = 'running'")

    def reset_jobs(self, agent_id):
        """Clear one agent's jobs, returning None if the worker is using one."""
        with self.connect() as db:
            # Block claims between checking for in-flight work and deleting jobs.
            db.execute("BEGIN IMMEDIATE")
            if self._has_running_job(db, agent_id):
                return None
            photo = db.execute("SELECT settings FROM agents WHERE id = ? AND kind = 'photo'", (agent_id,)).fetchone()
            if photo:
                settings = json.loads(photo["settings"])
                if settings.get("source") and settings.get("output"):
                    prefix = photo_path_key(settings["source"]).rstrip(os.sep) + os.sep
                    db.execute("""DELETE FROM processed_photo_files WHERE archive = ?
                        AND substr(source, 1, length(?)) = ?""", (photo_path_key(settings["output"]), prefix, prefix))
            return db.execute("DELETE FROM jobs WHERE agent_id = ?", (agent_id,)).rowcount

    def photo_history(self, archive, source):
        prefix = photo_path_key(source).rstrip(os.sep) + os.sep
        with self.connect() as db:
            return {(row["source"], row["source_version"]) for row in db.execute("""
                SELECT source, source_version FROM processed_photo_files
                WHERE archive = ? AND substr(source, 1, length(?)) = ?""", (photo_path_key(archive), prefix, prefix))}

    def recorded_photo_count(self, agent):
        settings = agent["settings"]
        sources = {source for source, _ in self.photo_history(settings["output"], settings["source"])}
        with self.connect() as db:
            completed = {photo_path_key(row[0]) for row in db.execute(
                "SELECT DISTINCT item FROM jobs WHERE agent_id = ? AND status = 'done'", (agent["id"],))}
        return len(sources - completed)

    def clear_recorded_photo_jobs(self, agent_id=None, *, connection=None):
        """Remove queued copies already recorded in the same archive, using SQLite only."""
        with (self.connect() if connection is None else nullcontext(connection)) as db:
            db.create_function("photo_path_key", 1, photo_path_key, deterministic=True)
            db.create_function("photo_version_key", 1, photo_version_key, deterministic=True)
            return db.execute("""DELETE FROM jobs
                WHERE status = 'queued' AND (? IS NULL OR agent_id = ?)
                  AND COALESCE(json_extract(result, '$.recycle_pending'), 0) = 0
                  AND EXISTS (
                      SELECT 1 FROM agents JOIN processed_photo_files AS history
                        ON history.archive = photo_path_key(COALESCE(json_extract(agents.settings, '$.output'), ''))
                       AND history.source = photo_path_key(jobs.item)
                       AND history.source_version = photo_version_key(jobs.version)
                      WHERE agents.id = jobs.agent_id AND agents.kind = 'photo'
                        AND json_extract(agents.settings, '$.output') IS NOT NULL
                  )""", (agent_id, agent_id)).rowcount

    def has_processed_photo(self, archive, source, *, version=None, digest=None):
        with self.connect() as db:
            return db.execute("""SELECT 1 FROM processed_photo_files WHERE archive = ? AND source = ?
                AND (source_version = ? OR source_hash = ?) LIMIT 1""",
                (photo_path_key(archive), photo_path_key(source), photo_version_key(version) if version else None,
                 digest)).fetchone() is not None

    @staticmethod
    def _has_running_job(db, agent_id):
        return db.execute(
            "SELECT 1 FROM jobs WHERE agent_id = ? AND status = 'running' LIMIT 1", (agent_id,),
        ).fetchone() is not None

    def claim(self, eligible, priority_kind="", *, photo_maintenance=False, tools=False):
        if not eligible and not photo_maintenance and not tools:
            return None
        placeholders = ", ".join("?" for _ in eligible) or "NULL"
        with self.connect() as db:
            row = db.execute(
                f"""UPDATE jobs SET status = 'running', updated = ?
                    WHERE id = (
                        SELECT jobs.id FROM jobs JOIN agents ON agents.id = jobs.agent_id
                        WHERE status = 'queued' AND available <= ?
                        AND ((agents.enabled = 1 AND agent_id IN ({placeholders}))
                             OR (? AND agents.kind = 'photo' AND item GLOB ?)
                             OR (? AND agents.kind = 'photo' AND item IN (?, ?))
                             OR (? AND agent_id = ? AND (item GLOB ? OR item GLOB ? OR item = ? OR item GLOB ? OR item GLOB ? OR item GLOB ? OR item = ?)))
                        ORDER BY (agents.kind = ?) DESC,
                            (CASE WHEN item GLOB ? OR item GLOB ? OR item GLOB ? OR item GLOB ? OR item = ? OR item = ?
                                   OR json_extract(jobs.result, '$.deletion_action') IN ('scan', 'recycle')
                                  THEN 1 ELSE 0 END) DESC, available, jobs.rowid LIMIT 1
                    )
                    RETURNING *""",
                (time.time(), time.time(), *eligible, photo_maintenance, PHOTO_DELETION_PREFIX + "*",
                 photo_maintenance, PHOTO_PEOPLE_SYNC, PHOTO_SHORTCUT_SYNC,
                 tools, TOOL_QUEUE_ID, PHOTO_DELETION_PREFIX + "*", PHOTO_LOCATION_REVIEW_PREFIX + "*",
                 PHOTO_SHORTCUT_REBUILD, PHOTO_PERSON_RENAME_PREFIX + "*", PHOTO_PEOPLE_BACKFILL_PREFIX + "*",
                 PHOTO_VISUAL_TAG_PREFIX + "*", PHOTO_HISTORY_IMPORT,
                 priority_kind, PHOTO_LOCATION_REVIEW_PREFIX + "*", PHOTO_PERSON_RENAME_PREFIX + "*",
                 PHOTO_PEOPLE_BACKFILL_PREFIX + "*", PHOTO_VISUAL_TAG_PREFIX + "*",
                 PHOTO_SHORTCUT_REBUILD, PHOTO_HISTORY_IMPORT),
            ).fetchone()
        return self.decode_job(row) if row else None

    def queue_photo_shortcuts(self, agent_id, version, result):
        now = time.time()
        with self.connect() as db:
            db.execute("""INSERT OR IGNORE INTO jobs (id, agent_id, item, version, result, updated, discovered)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                       (uuid4().hex, agent_id, PHOTO_SHORTCUT_SYNC, version, json.dumps(result), now, now))

    @staticmethod
    def decode_job(row):
        return dict(row) | {"result": json.loads(row["result"]) if row["result"] else None}

    def transition(self, job_id, expected, status, result, *, connection=None):
        with (self.connect() if connection is None else nullcontext(connection)) as db:
            cursor = db.execute(
                """UPDATE jobs SET status = ?, result = ?, updated = ?, error = NULL,
                                     attempts = 0, available = 0
                   WHERE id = ? AND status = ?""",
                (status, json.dumps(result), time.time(), job_id, expected),
            )
            if (cursor.rowcount and result and (status == "done" or result.get("recycle_pending"))
                    and result.get("sha256") and result.get("outputs")):
                photo = db.execute("""SELECT jobs.item, jobs.version, json_extract(agents.settings, '$.output')
                    FROM jobs JOIN agents ON agents.id = jobs.agent_id WHERE jobs.id = ? AND agents.kind = 'photo'""",
                    (job_id,)).fetchone()
                if photo and photo[2]:
                    source, version, archive = photo
                    db.execute("""INSERT INTO processed_photo_files VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(archive, source, source_version) DO UPDATE SET
                        source_hash = excluded.source_hash, destination = excluded.destination""",
                        (photo_path_key(archive), photo_path_key(source), photo_version_key(version),
                         result["sha256"], result["outputs"][0]))
            return cursor.rowcount == 1

    def fail(self, job, error):
        attempts = job["attempts"] + 1
        now = time.time()
        delay = max(5 * attempts, min(getattr(error, "retry_after", None) or 0, 900))
        with self.connect() as db:
            db.execute(
                """UPDATE jobs SET status = ?, attempts = ?, available = ?, updated = ?, error = ?
                   WHERE id = ? AND status = 'running'""",
                ("failed" if attempts >= MAX_ATTEMPTS else "queued", attempts,
                 now + delay, now, str(error)[:500], job["id"]),
            )

    def retry(self, job_id):
        with self.connect() as db:
            db.execute(
                """UPDATE jobs SET status = 'queued', available = 0, attempts = 0, error = NULL
                   WHERE id = ? AND status = 'failed'""",
                (job_id,),
            )

    def jobs(self, agent_id, statuses, limit=20, oldest_first=False, *, include_deletion=True):
        placeholders = ", ".join("?" for _ in statuses)
        order = "ASC" if oldest_first else "DESC"
        with self.connect() as db:
            rows = db.execute(
                f"""SELECT * FROM jobs WHERE agent_id = ? AND status IN ({placeholders})
                    AND (? OR item NOT GLOB ?)
                    ORDER BY updated {order} LIMIT ?""",
                (agent_id, *statuses, include_deletion, PHOTO_DELETION_PREFIX + "*", limit),
            )
            return [self.decode_job(row) for row in rows]

    def counts(self, agent_id, *, include_deletion=True):
        with self.connect() as db:
            return dict(db.execute(
                "SELECT status, COUNT(*) FROM jobs WHERE agent_id = ? AND (? OR item NOT GLOB ?) GROUP BY status",
                (agent_id, include_deletion, PHOTO_DELETION_PREFIX + "*"),
            ).fetchall())

    def completed_version(self, agent_id, item, digest):
        """A file can get new timestamps even when its contents are unchanged."""
        with self.connect() as db:
            return db.execute(
                """SELECT 1 FROM jobs WHERE agent_id = ? AND item = ? AND status = 'done'
                   AND json_extract(result, '$.sha256') = ? LIMIT 1""",
                (agent_id, item, digest),
            ).fetchone() is not None
