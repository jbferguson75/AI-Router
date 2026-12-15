"""Photo organizer template, local reference gallery, and export actions."""

from datetime import date
import hashlib
import json
import math
import os
from pathlib import Path, PureWindowsPath
from subprocess import SubprocessError
from tempfile import TemporaryDirectory
import time
import unicodedata
from uuid import uuid4
from xml.etree import ElementTree

from agent_store import PHOTO_PEOPLE_SYNC, PHOTO_SHORTCUT_SYNC, photo_path_key, photo_version_key
from media_dates import capture_day, file_creation_year, file_modified_date, photo_capture_date
from photo_faces import FaceModels, atomic_write
from photo_image import HEIF_EXTENSIONS, capture_exif, heif_to_jpeg
from photo_locations import (
    city_folder_name, location_keywords, nearest_city, nearest_saved_place, normalize_location_name, photo_coordinates,
)
from photo_people import consolidate_people_links, convert_people_links, replace_people_paths
from photo_shortcuts import (
    SHORTCUT_EXTENSIONS, onedrive_root, shortcut_paths, shortcut_target, web_photo_url, windows_web_url, write_shortcuts,
)
from photo_subjects import suggest_visual_tags
from photo_videos import VIDEO_EXTENSIONS, exiftool_path, tag_video, video_capture_year, video_metadata


PHOTO_KIND = "photo"
EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
MEDIA_EXTENSIONS = EXTENSIONS | HEIF_EXTENSIONS | VIDEO_EXTENSIONS
EMBEDDED_KEYWORDS = EXTENSIONS - {".bmp"}
XMP_SUBJECT = "Xmp.dc.subject"
FOLDER_KEYWORDS = {"location", "locations", "people"}
MAX_IMAGE_BYTES = 64 * 1024 * 1024
REVIEW_HOLD_SECONDS = 120
EARLIEST_NAME_DATE = date.min.isoformat()
# Use OpenCV's example SFace threshold for suggestions and stricter rules for automatic matches.
MIN_SUGGESTION = 0.363
MIN_MATCH = 0.50
MIN_MARGIN = 0.08


def keyword_sidecar(names):
    root = ElementTree.Element("x:xmpmeta", {
        "xmlns:x": "adobe:ns:meta/",
        "xmlns:rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
        "xmlns:dc": "http://purl.org/dc/elements/1.1/",
    })
    rdf = ElementTree.SubElement(root, "rdf:RDF")
    description = ElementTree.SubElement(rdf, "rdf:Description", {"rdf:about": ""})
    subject = ElementTree.SubElement(description, "dc:subject")
    keywords = ElementTree.SubElement(subject, "rdf:Bag")
    for name in names:
        ElementTree.SubElement(keywords, "rdf:li").text = name
    return ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)


def embed_keywords(data, names, *, omit=()):
    try:
        from pyexiv2 import ImageData
    except ImportError as error:
        raise RuntimeError("Install requirements-photo.txt with the app's Python to embed tags.") from error

    with ImageData(data) as image:
        existing = image.read_xmp().get(XMP_SUBJECT, [])
        if isinstance(existing, str):
            existing = [existing]
        keywords = list(dict.fromkeys([*(tag for tag in existing if tag.casefold() not in omit), *names]))
        if keywords == existing:
            return data
        image.modify_xmp({XMP_SUBJECT: keywords})
        tagged = image.get_bytes()
    with ImageData(tagged) as image:
        if image.read_xmp().get(XMP_SUBJECT) != keywords:
            raise ValueError("Could not verify the embedded photo tags.")
    return tagged


class StalePhoto(Exception):
    """The source photo vanished or changed after it was queued."""


def photo_settings(source, output):
    if not source.strip() or not output.strip():
        raise ValueError("Enter both an input folder and an output folder.")
    input_dir = Path(source.strip()).expanduser().resolve()
    output_dir = Path(output.strip()).expanduser().resolve()
    if not input_dir.is_dir():
        raise ValueError("The input folder must already exist.")
    if output_dir.is_relative_to(input_dir) or input_dir.is_relative_to(output_dir):
        raise ValueError("Choose separate, non-overlapping input and output folders.")
    if output_dir.exists() and not output_dir.is_dir():
        raise ValueError("The output path must be a folder.")
    return {"source": str(input_dir), "output": str(output_dir), "automatic": False}


def person_name(value):
    name = unicodedata.normalize("NFC", value.strip())
    if (not name or len(name) > 60 or name.endswith(".") or PureWindowsPath(name).is_reserved()
            or any(character in '<>:"/\\|?*' or ord(character) < 32 for character in name)):
        raise ValueError("Enter a name that can be used as a folder name (up to 60 characters).")
    return name


def person_alias(value):
    name = unicodedata.normalize("NFC", value.strip())
    if not name or len(name) > 60 or not name.isprintable():
        raise ValueError("Enter a printable name up to 60 characters.")
    return name


def subject_categories(text):
    categories = [person_name(line) for line in text.splitlines() if line.strip()]
    if len({name.casefold() for name in categories}) != len(categories):
        raise ValueError("Enter each subject category once.")
    return categories


def visual_model(agent, job):
    settings = agent["settings"]
    since = settings.get("visual_tags_since")
    return settings.get("vision_model", "") if since is not None and job["discovered"] >= since else ""


def photo_decision(agent, result, names, descriptive_tags=(), *, city=None):
    result = dict(result)
    for key in ("categories", "category_folders", "suggested_categories", "learned_categories"):
        result.pop(key, None)
    return result | {
        "tags": sorted(set(names)),
        "descriptive_tags": list(descriptive_tags),
        "city": city,
        "recycle": bool(agent["settings"].get("recycle_originals")),
    }


def recycle_source(source):
    if os.name == "nt":
        # Require the backend that can reject permanent deletion on Windows.
        from send2trash.win.modern import send2trash
    else:
        from send2trash import send2trash
    send2trash(str(source))


def link_output(primary, target):
    if not target.exists():
        target.hardlink_to(primary)
    elif not target.samefile(primary):
        # A previous version may have published a separate copy before a retry.
        with TemporaryDirectory(dir=target.parent, prefix=".photo-link-") as directory:
            link = Path(directory) / target.name
            link.hardlink_to(primary)
            link.replace(target)


def previous_category_directories(root, result):
    categories = list(result.get("categories", []))
    selected = {category.casefold() for category in categories}
    people = [person_name(name) for name in result["tags"]]
    city = result.get("city")
    if people and "people" not in selected:
        categories.append("People")
    if city and "location" not in selected:
        categories.append("Location")

    directories = []
    for category in categories:
        folder = root / person_name(category)
        if category.casefold() == "people" and people:
            directories.extend(folder / person for person in people)
        elif category.casefold() == "location" and city:
            directories.append(folder / city_folder_name(city))
        else:
            directories.append(folder)
    return directories


def legacy_output_directories(root, result):
    categories = result.get("categories", [])
    directories = [root / "Subjects" / person_name(name) for name in categories]
    people_root = root / "People" if categories else root
    directories.extend(people_root / person_name(name) for name in result["tags"])
    if city := result.get("city"):
        directories.append(root / "Locations" / city_folder_name(city))
    return directories


def previous_export_directories(root, result, filename):
    directories = previous_category_directories(root, result)
    if not result.get("category_folders"):
        legacy = legacy_output_directories(root, result)
        if any((directory / filename).exists() or (directory / filename).with_suffix(".xmp").exists()
               for directory in legacy if directory not in directories):
            return legacy
    if not directories and result.get("descriptive_tags"):
        directories = [root]
    if any((directory / filename).exists() or (directory / filename).with_suffix(".xmp").exists()
           for directory in directories):
        return directories
    return None


def legacy_photo_filename(job):
    source = Path(job["item"])
    extension = ".jpg" if source.suffix.lower() in HEIF_EXTENSIONS else source.suffix.lower()
    return f"{source.stem[:60]}--{job['id']}{extension}"


def select_photo_filename(job, directories, output_hash, source_hash, sidecar, shortcuts):
    source = Path(job["item"])
    original = source.with_suffix(".jpg").name if source.suffix.lower() in HEIF_EXTENSIONS else source.name
    fallback = legacy_photo_filename(job)
    primary = directories[0] / fallback
    # Resume a partially published export under its existing name, including pre-upgrade copies.
    names = (fallback, original) if primary.is_file() else (original, fallback)
    for filename in names:
        primary = directories[0] / filename
        for directory in directories:
            target = directory / filename
            metadata = target.with_suffix(".xmp")
            if directory.resolve() != directory or target.resolve() != target:
                raise ValueError("An output path points to a different location.")
            if shortcuts and target != primary:
                if any(path.exists() and shortcut_target(path) != primary
                       for path in shortcut_paths(primary, directory)):
                    break
            if target.exists() and (not target.is_file()
                                    or hashlib.sha256(target.read_bytes()).hexdigest() not in (output_hash, source_hash)):
                break
            if sidecar is not None:
                if metadata.resolve() != metadata:
                    raise ValueError("An output tag path points to a different location.")
                if metadata.exists() and (not metadata.is_file() or metadata.read_bytes() != sidecar):
                    break
        else:
            return filename
    raise ValueError(f"The output already contains a different file: {original}")


def make_year_folders(root, year):
    year_root = root / f"{year:04d}"
    for name in ("Locations", "People", "Videos"):
        folder = year_root / name
        if folder.resolve() != folder:
            raise ValueError("An output folder points to a different location.")
        folder.mkdir(parents=True, exist_ok=True)
    return year_root


class PhotoGallery:
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS shared_photo_people (
                    name_key TEXT PRIMARY KEY,
                    name TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS shared_photo_references (
                    digest TEXT NOT NULL,
                    name_key TEXT NOT NULL REFERENCES shared_photo_people(name_key),
                    embedding TEXT NOT NULL,
                    PRIMARY KEY (digest, name_key)
                );
                CREATE TABLE IF NOT EXISTS shared_photo_aliases (
                    alias_key TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    person_key TEXT NOT NULL REFERENCES shared_photo_people(name_key)
                );
                CREATE TABLE IF NOT EXISTS shared_photo_name_redirects (
                    alias_key TEXT PRIMARY KEY,
                    person_key TEXT NOT NULL REFERENCES shared_photo_people(name_key)
                );
                CREATE TABLE IF NOT EXISTS shared_photo_gallery_state (
                    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                    revision INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS shared_photo_places (
                    latitude REAL NOT NULL,
                    longitude REAL NOT NULL,
                    name TEXT NOT NULL,
                    PRIMARY KEY (latitude, longitude)
                );
                CREATE TABLE IF NOT EXISTS shared_photo_location_decisions (
                    digest TEXT PRIMARY KEY,
                    name TEXT
                );
                CREATE TABLE IF NOT EXISTS photo_review_holds (
                    session_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                    expires REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS photo_review_holds_job ON photo_review_holds (job_id, expires);
            """)
            self._migrate_name_dates(db)
            if self._revision(db) is None:
                self._migrate_gallery(db)

    @staticmethod
    def _migrate_name_dates(db):
        exists = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"
        if db.execute(exists, ("shared_photo_name_dates",)).fetchone():
            return
        db.execute("BEGIN IMMEDIATE")
        if not db.execute(exists, ("shared_photo_name_dates",)).fetchone():
            db.execute("""CREATE TABLE shared_photo_name_dates (
                person_key TEXT NOT NULL REFERENCES shared_photo_people(name_key),
                effective_date TEXT NOT NULL,
                name TEXT NOT NULL,
                PRIMARY KEY (person_key, effective_date)
            )""")
            if db.execute(exists, ("shared_photo_name_years",)).fetchone():
                db.execute("""INSERT INTO shared_photo_name_dates
                    SELECT person_key, printf('%04d-01-01', first_year), name FROM shared_photo_name_years""")
                db.execute("DELETE FROM shared_photo_name_years")
        db.commit()

    def _migrate_gallery(self, db):
        db.execute("BEGIN IMMEDIATE")
        if self._revision(db) is not None:
            return
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table in ("photo_people", "photo_references"):
            if table in tables:
                db.execute(f"""INSERT OR IGNORE INTO shared_photo_people (name_key, name)
                    SELECT name_key, name FROM {table} ORDER BY rowid""")
        if "photo_references" in tables:
            db.execute("""INSERT OR IGNORE INTO shared_photo_references (digest, name_key, embedding)
                SELECT digest, name_key, embedding FROM photo_references ORDER BY agent_id""")
        if "photo_places" in tables:
            db.execute("""INSERT OR IGNORE INTO shared_photo_places (latitude, longitude, name)
                SELECT latitude, longitude, name FROM photo_places ORDER BY agent_id""")
        revision = 0
        if "photo_gallery_state" in tables:
            revision = db.execute("SELECT COALESCE(MAX(revision), 0) FROM photo_gallery_state").fetchone()[0] + 1
        elif "photo_references" in tables:
            revision = 1
        db.execute("INSERT INTO shared_photo_gallery_state VALUES (1, ?)", (revision,))
        self._queue_stale_reviews(db, revision)

    def reference_snapshot(self):
        with self.store.connect() as db:
            db.execute("BEGIN")
            revision = self._revision(db)
            rows = db.execute(
                """SELECT name, embedding FROM shared_photo_references
                   JOIN shared_photo_people USING (name_key) ORDER BY name""",
            )
            return revision, [(row["name"], json.loads(row["embedding"])) for row in rows]

    @staticmethod
    def _revision(db):
        row = db.execute("SELECT revision FROM shared_photo_gallery_state WHERE singleton = 1").fetchone()
        return row[0] if row else None

    def refresh_reviews(self, agent_id):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._queue_stale_reviews(db, self._revision(db), agent_id)
            self._queue_location_reviews(db, agent_id)

    def hold_review(self, agent_id, job_id, session_id):
        """Keep the photo open for this session while background matching continues."""
        with self.store.connect() as db:
            now = time.time()
            db.execute("DELETE FROM photo_review_holds WHERE expires <= ?", (now,))
            held = db.execute("""
                INSERT INTO photo_review_holds (session_id, job_id, expires)
                SELECT ?, id, ? FROM jobs WHERE id = ? AND agent_id = ? AND status = 'review'
                ON CONFLICT (session_id) DO UPDATE SET job_id = excluded.job_id, expires = excluded.expires
                """, (session_id, now + REVIEW_HOLD_SECONDS, job_id, agent_id))
            if held.rowcount:
                return self.store.decode_job(db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())
        return None

    def renew_review_hold(self, job_id, session_id):
        with self.store.connect() as db:
            db.execute("""UPDATE photo_review_holds SET expires = ? WHERE job_id = ? AND session_id = ?
                AND EXISTS (SELECT 1 FROM jobs WHERE id = ? AND status = 'review')""",
                       (time.time() + REVIEW_HOLD_SECONDS, job_id, session_id, job_id))

    def release_review_hold(self, session_id):
        with self.store.connect() as db:
            db.execute("DELETE FROM photo_review_holds WHERE session_id = ?", (session_id,))

    @staticmethod
    def _saved_places(db):
        return db.execute(
            "SELECT latitude, longitude, name FROM shared_photo_places ORDER BY latitude, longitude",
        ).fetchall()

    def _queue_location_reviews(self, db, agent_id=None):
        rows = db.execute("""
            SELECT job.id, job.status, job.result,
                   leader.status IN ('review', 'queued', 'running') AND owner.enabled = 1
                   AND json_extract(leader.result, '$.location_prompt') = 1
                   AND json_type(leader.result, '$.tags') IS NULL AS leader_active
            FROM jobs AS job
            LEFT JOIN jobs AS leader ON leader.id = json_extract(job.result, '$.location_leader')
            LEFT JOIN agents AS owner ON owner.id = leader.agent_id
            WHERE (? IS NULL OR job.agent_id = ?)
              AND job.status IN ('location_wait', 'review')
              AND json_type(job.result, '$.gps_coordinates') = 'array'
              AND json_type(job.result, '$.tags') IS NULL
              AND NOT EXISTS (SELECT 1 FROM photo_review_holds
                              WHERE job_id = job.id AND expires > ?)
            """, (agent_id, agent_id, time.time())).fetchall()
        if not rows:
            return
        places = self._saved_places(db)
        for row in rows:
            result = json.loads(row["result"])
            matched = nearest_saved_place(*result["gps_coordinates"], places)
            waiting = row["status"] == "location_wait" or result.get("location_prompt")
            if (waiting and matched) or (row["status"] == "location_wait" and not row["leader_active"]):
                self.store.transition(row["id"], row["status"], "queued", result | {"refresh_location": True}, connection=db)
            elif matched and matched != result.get("gps_city"):
                self.store.transition(row["id"], "review", "review", result | {"gps_city": matched}, connection=db)

    def location_review_leader(self, job_id, coordinates):
        with self.store.connect() as db:
            candidates = db.execute("""
                SELECT json_extract(jobs.result, '$.gps_coordinates[0]'),
                       json_extract(jobs.result, '$.gps_coordinates[1]'), jobs.id
                FROM jobs JOIN agents ON agents.id = jobs.agent_id
                WHERE jobs.id != ? AND agents.enabled = 1 AND jobs.status IN ('review', 'queued', 'running')
                  AND json_extract(jobs.result, '$.location_prompt') = 1
                  AND json_type(jobs.result, '$.tags') IS NULL
                ORDER BY jobs.rowid
                """, (job_id,)).fetchall()
        return nearest_saved_place(*coordinates, candidates)

    def _advance_revision(self, db):
        revision, = db.execute(
            "UPDATE shared_photo_gallery_state SET revision = revision + 1 WHERE singleton = 1 RETURNING revision",
        ).fetchone()
        self._queue_stale_reviews(db, revision)

    @staticmethod
    def _queue_stale_reviews(db, revision, agent_id=None):
        if revision:
            now = time.time()
            db.execute(
                """UPDATE jobs SET status = 'queued', available = 0, attempts = 0,
                       updated = ?, error = NULL, result = json_set(result, '$.refresh_faces', 1)
                   WHERE status = 'review' AND (? IS NULL OR agent_id = ?)
                     AND agent_id IN (SELECT id FROM agents WHERE kind = 'photo')
                     AND COALESCE(json_extract(result, '$.reference_revision'), 0) < ?
                     AND NOT EXISTS (SELECT 1 FROM photo_review_holds
                                     WHERE job_id = jobs.id AND expires > ?)
                     AND EXISTS (SELECT 1 FROM json_each(result, '$.faces') AS face
                                 WHERE json_extract(face.value, '$.name') IS NULL)""",
                (now, agent_id, agent_id, revision, now),
            )

    def people(self):
        with self.store.connect() as db:
            return dict(db.execute(
                """SELECT name, COUNT(digest) FROM shared_photo_people
                   LEFT JOIN shared_photo_references USING (name_key)
                   GROUP BY name_key ORDER BY name""",
            ).fetchall())

    @staticmethod
    def _person_catalog(db):
        people = {key: {"name": name, "aliases": [], "name_dates": {}} for key, name in db.execute(
            "SELECT name_key, name FROM shared_photo_people ORDER BY name",
        )}
        keys = {person["name"].casefold(): key for key, person in people.items()}
        for alias_key, name, key in db.execute("SELECT alias_key, name, person_key FROM shared_photo_aliases ORDER BY name"):
            keys[alias_key] = key
            if name.casefold() != people[key]["name"].casefold():
                people[key]["aliases"].append(name)
        keys.update(db.execute("SELECT alias_key, person_key FROM shared_photo_name_redirects"))
        for key, effective, name in db.execute(
                "SELECT person_key, effective_date, name FROM shared_photo_name_dates ORDER BY effective_date"):
            people[key]["name_dates"][effective] = name
            keys[name.casefold()] = key
        return people, keys

    def person_details(self):
        with self.store.connect() as db:
            people, _ = self._person_catalog(db)
            counts = dict(db.execute("SELECT name_key, COUNT(*) FROM shared_photo_references GROUP BY name_key"))
        return {key: person | {"references": counts.get(key, 0)} for key, person in people.items()}

    @staticmethod
    def _resolve_names(db, names):
        people, keys = PhotoGallery._person_catalog(db)
        return {name.casefold(): keys.get(name.casefold(), name.casefold()) for name in names}, people

    def apply_person_names(self, result):
        with self.store.connect() as db:
            keys, people = self._resolve_names(db, result["tags"])
        names = {keys[name.casefold()]: name for name in result["tags"]}
        return self._apply_names(result, names, people)

    @staticmethod
    def _apply_names(result, names, people):
        capture_date = result.get("capture_date")
        if not capture_date and (year := result.get("year")):
            capture_date = f"{year:04d}-01-01"
        resolved = [PhotoGallery.names_for_date(people[key], capture_date) if key in people
                    else (name, ()) for key, name in names.items()]
        tags = sorted({name for name, _ in resolved})
        return result | {
            "tags": tags,
            "person_aliases": sorted({alias for _, aliases in resolved for alias in aliases} - set(tags)),
        }

    @staticmethod
    def names_for_date(person, capture_date):
        history = person["name_dates"]
        if not history:
            return person["name"], person["aliases"]
        entered = [name for start, name in history.items() if capture_date is None or start <= capture_date]
        preferred = entered[-1] if entered else next(iter(history.values()))
        dated = {name.casefold() for name in history.values()}
        aliases = {alias for alias in person["aliases"] if alias.casefold() not in dated}
        aliases.update(entered[:-1])
        return preferred, sorted(alias for alias in aliases if alias.casefold() != preferred.casefold())

    def set_name_from_date(self, key, preferred, effective, *, earlier=None, replace_date=None):
        preferred = person_name(preferred)
        if type(effective) is not date or effective == date.min:
            raise ValueError("Choose a valid effective date for the new name.")
        starts = effective.isoformat()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            people, keys = self._person_catalog(db)
            if key not in people:
                raise ValueError("This person is no longer in the gallery.")
            history = people[key]["name_dates"]
            if replace_date is not None and (replace_date == EARLIEST_NAME_DATE or replace_date not in history):
                raise ValueError("That saved name change is no longer available.")
            if starts in history and starts != replace_date:
                raise ValueError("A name change already uses that date. Select it to edit.")
            baseline = history.get(EARLIEST_NAME_DATE) if history else person_name(earlier or people[key]["name"])
            for name in (preferred, baseline):
                if keys.get(name.casefold(), key) != key:
                    raise ValueError(f"{name} already belongs to another person. Merge the records first.")
            rows = [(key, starts, preferred)]
            if not history:
                rows.insert(0, (key, EARLIEST_NAME_DATE, baseline))
            replaced_name = None
            if replace_date is not None:
                db.execute("DELETE FROM shared_photo_name_dates WHERE person_key = ? AND effective_date = ?",
                           (key, replace_date))
                replaced_name = history.pop(replace_date)
            db.executemany("INSERT INTO shared_photo_name_dates VALUES (?, ?, ?)", rows)
            history = {EARLIEST_NAME_DATE: baseline, **history, starts: preferred}
            latest = history[max(history)]
            former = people[key]["name"]
            dated = {name.casefold() for name in history.values()}
            if replaced_name and replaced_name.casefold() not in dated:
                db.execute("DELETE FROM shared_photo_aliases WHERE alias_key = ? AND person_key = ?",
                           (replaced_name.casefold(), key))
                db.execute("INSERT OR IGNORE INTO shared_photo_name_redirects VALUES (?, ?)", (replaced_name.casefold(), key))
            if not people[key]["name_dates"] and former.casefold() not in dated:
                db.execute("INSERT OR IGNORE INTO shared_photo_aliases VALUES (?, ?, ?)", (former.casefold(), former, key))
            db.execute("UPDATE shared_photo_people SET name = ? WHERE name_key = ?", (latest, key))
            self._advance_revision(db)

    def update_person(self, key, preferred, aliases):
        preferred = person_name(preferred)
        aliases = [person_alias(name) for name in aliases if name.strip()]
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            people, keys = self._person_catalog(db)
            if key not in people:
                raise ValueError("This person is no longer in the gallery.")
            old_name = people[key]["name"]
            if preferred != old_name and people[key]["name_dates"]:
                raise ValueError("Use Name changes by photo date for a dated name change, or Tools → Rename a person for a spelling correction.")
            for name in (preferred, *aliases):
                if keys.get(name.casefold(), key) != key:
                    raise ValueError(f"{name} already belongs to another person. Use Merge people to combine them.")
            db.execute("UPDATE shared_photo_people SET name = ? WHERE name_key = ?", (preferred, key))
            db.executemany("INSERT OR IGNORE INTO shared_photo_aliases VALUES (?, ?, ?)",
                           ((name.casefold(), name, key) for name in (old_name, *aliases)
                            if name.casefold() != preferred.casefold()))
            if preferred != old_name:
                self._queue_people_sync(db, preferred, [old_name, *people[key]["aliases"]])
                self._advance_revision(db)

    def merge_people(self, target, source):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            people, _ = self._person_catalog(db)
            if target == source or source not in people or target not in people:
                raise ValueError("Choose two different people in the gallery.")
            preferred = people[target]["name"]
            former = people[source]["name"]
            history = self._merge_name_dates(db, people, target, source)
            db.execute("""INSERT OR IGNORE INTO shared_photo_references (digest, name_key, embedding)
                SELECT digest, ?, embedding FROM shared_photo_references WHERE name_key = ?""", (target, source))
            db.execute("DELETE FROM shared_photo_references WHERE name_key = ?", (source,))
            db.execute("UPDATE shared_photo_aliases SET person_key = ? WHERE person_key = ?", (target, source))
            db.execute("UPDATE shared_photo_name_redirects SET person_key = ? WHERE person_key = ?", (target, source))
            db.execute("INSERT OR IGNORE INTO shared_photo_aliases VALUES (?, ?, ?)", (former.casefold(), former, target))
            db.execute("DELETE FROM shared_photo_people WHERE name_key = ?", (source,))
            if history:
                db.execute("UPDATE shared_photo_people SET name = ? WHERE name_key = ?", (history[max(history)], target))
                if preferred.casefold() not in {name.casefold() for name in history.values()}:
                    db.execute("INSERT OR IGNORE INTO shared_photo_aliases VALUES (?, ?, ?)",
                               (preferred.casefold(), preferred, target))
            else:
                self._queue_people_sync(db, preferred, [former, *people[source]["aliases"], *people[target]["aliases"]])
            self._advance_revision(db)

    @staticmethod
    def _merge_name_dates(db, people, target, source):
        target_dates, source_dates = people[target]["name_dates"], people[source]["name_dates"]
        if source_dates and target_dates:
            raise ValueError("Both records have dated names. Resolve their name histories before merging.")
        if source_dates:
            db.execute("UPDATE shared_photo_name_dates SET person_key = ? WHERE person_key = ?", (target, source))
        return target_dates or source_dates

    def correct_person_name(self, db, old, new, *, merge=False):
        """Change the shared label without continuing to export the spelling being replaced."""
        old_key, new_key = old.casefold(), new.casefold()
        people, keys = self._person_catalog(db)
        source, target = keys.get(old_key), keys.get(new_key)
        key = target or source
        history = people[key]["name_dates"] if key else {}
        if source and target and source != target:
            if not merge:
                raise ValueError("The corrected name already belongs to another person. Select Merge face references to combine them.")
            history = self._merge_name_dates(db, people, target, source)
            db.execute("""INSERT OR IGNORE INTO shared_photo_references (digest, name_key, embedding)
                SELECT digest, ?, embedding FROM shared_photo_references WHERE name_key = ?""", (target, source))
            db.execute("DELETE FROM shared_photo_references WHERE name_key = ?", (source,))
            db.execute("UPDATE shared_photo_aliases SET person_key = ? WHERE person_key = ?", (target, source))
            db.execute("UPDATE shared_photo_name_redirects SET person_key = ? WHERE person_key = ?", (target, source))
            db.execute("DELETE FROM shared_photo_people WHERE name_key = ?", (source,))
        dated_spelling = any(name.casefold() == old_key for name in history.values())
        if dated_spelling:
            history = {effective: new if name.casefold() == old_key else name for effective, name in history.items()}
            db.executemany("UPDATE shared_photo_name_dates SET name = ? WHERE person_key = ? AND effective_date = ?",
                           ((name, key, effective) for effective, name in history.items()))
        if key:
            preferred = history[max(history)] if history else new
            db.execute("UPDATE shared_photo_people SET name = ? WHERE name_key = ?", (preferred, key))
        else:
            key = uuid4().hex
            db.execute("INSERT INTO shared_photo_people VALUES (?, ?)", (key, new))
        for former in {people[person]["name"] for person in (source, target) if person}:
            if former.casefold() not in {old_key, new_key}:
                db.execute("INSERT OR IGNORE INTO shared_photo_aliases VALUES (?, ?, ?)",
                           (former.casefold(), former, key))
        db.execute("DELETE FROM shared_photo_aliases WHERE alias_key IN (?, ?) AND person_key = ?", (old_key, new_key, key))
        if history and not dated_spelling and new_key not in {name.casefold() for name in history.values()}:
            db.execute("INSERT OR IGNORE INTO shared_photo_aliases VALUES (?, ?, ?)", (new_key, new, key))
        db.execute("DELETE FROM shared_photo_name_redirects WHERE alias_key = ?", (new_key,))
        if old_key != new_key:
            db.execute("""INSERT INTO shared_photo_name_redirects VALUES (?, ?)
                ON CONFLICT (alias_key) DO UPDATE SET person_key = excluded.person_key""", (old_key, key))

        names = {old_key, new_key}
        if not history:
            names.update(people[person]["name"].casefold() for person in (source, target) if person)
        rows = db.execute("""SELECT jobs.id, jobs.result FROM jobs JOIN agents ON jobs.agent_id = agents.id
            WHERE agents.kind = 'photo' AND jobs.status IN ('queued', 'review', 'location_wait')
            AND json_type(jobs.result, '$.faces') = 'array'
            AND COALESCE(json_extract(jobs.result, '$.recycle_pending'), 0) = 0""").fetchall()
        for row in rows:
            result = json.loads(row["result"])
            for face in result["faces"]:
                for field in ("name", "suggestion"):
                    if face.get(field) and face[field].casefold() in names:
                        face[field] = new
            updated = json.dumps(result)
            if json.loads(row["result"]) != result:
                db.execute("UPDATE jobs SET result = ? WHERE id = ?", (updated, row["id"]))
        self._advance_revision(db)

    @staticmethod
    def _queue_people_sync(db, preferred, old_names):
        now = time.time()
        result = json.dumps({"preferred": preferred, "old_names": list(dict.fromkeys(old_names))})
        for agent_id, in db.execute("SELECT id FROM agents WHERE kind = 'photo'").fetchall():
            operation = uuid4().hex
            db.execute("""INSERT INTO jobs (id, agent_id, item, version, result, updated, discovered)
                VALUES (?, ?, ?, ?, ?, ?, ?)""", (operation, agent_id, PHOTO_PEOPLE_SYNC, operation, result, now, now))

    def location_from_photo(self, data):
        return self.location_from_coordinates(photo_coordinates(data))

    def location_from_coordinates(self, coordinates):
        if coordinates is None:
            return None
        with self.store.connect() as db:
            places = self._saved_places(db)
        return nearest_saved_place(*coordinates, places) or normalize_location_name(nearest_city(*coordinates) or "")

    def location_without_gps(self, digest):
        with self.store.connect() as db:
            decision = db.execute(
                "SELECT name FROM shared_photo_location_decisions WHERE digest = ?", (digest,),
            ).fetchone()
        return decision["name"] if decision else None

    def enroll(self, name, data, model):
        name = person_alias(name)
        if len(data) > MAX_IMAGE_BYTES:
            raise ValueError("Choose a reference photo under 64 MiB.")
        faces = model.faces(data)
        if len(faces) != 1:
            raise ValueError("A reference photo must contain exactly one detectable face.")
        key = name.casefold()
        digest = hashlib.sha256(data).hexdigest()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM shared_photo_references WHERE digest = ?", (digest,)).fetchone():
                raise ValueError("This reference photo is already enrolled in the shared gallery.")
            keys, people = self._resolve_names(db, [name])
            key = keys[key]
            if key not in people:
                db.execute("INSERT INTO shared_photo_people VALUES (?, ?)", (key, person_name(name)))
            db.execute(
                "INSERT INTO shared_photo_references (digest, name_key, embedding) VALUES (?, ?, ?)",
                (digest, key, json.dumps(faces[0][1])),
            )
            self._advance_revision(db)

    def save_review(self, job_id, decision, assignments, data):
        """Commit the reviewed job and any new face or location references together."""
        if hashlib.sha256(data).hexdigest() != decision["sha256"]:
            raise StalePhoto("The photo changed after it was scanned. Its new version will be scanned separately.")
        names = {name.casefold(): name for name in map(person_alias, decision["tags"])}
        faces = decision["faces"]
        missing = [index for index in assignments if "embedding" not in faces[index - 1]]
        detected = {}
        if missing:
            try:
                for box, embedding in FaceModels().faces(data):
                    key = tuple(box)
                    detected[key] = None if key in detected else embedding
            except Exception as error:
                decision["face_reference_note"] = f"Could not recover face references · {error}"[:500]

        references = []
        for index, name in assignments.items():
            name_key = person_alias(name).casefold()
            face = faces[index - 1]
            box = face["box"]
            embedding = face.get("embedding") or detected.get(tuple(box))
            if not embedding:
                decision.setdefault("face_reference_note", "A face could not be verified for reference learning.")
                continue
            digest = hashlib.sha256(json.dumps([decision["sha256"], index, box]).encode()).hexdigest()
            references.append((name_key, f"review:{digest}", json.dumps(embedding)))

        cleaned = [{key: value for key, value in face.items() if key != "embedding"} for face in faces]
        reviewed = decision | {"faces": cleaned, "reviewed": True}
        place = decision.get("city")
        coordinates = photo_coordinates(data) if place and place != decision.get("gps_city") else None
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            keys, people = self._resolve_names(db, names.values())
            names = {keys[key]: name for key, name in names.items()}
            new_people = [(key, person_name(name)) for key, name in names.items() if key not in people]
            reviewed = self._apply_names(reviewed, names, people)
            if not self.store.transition(job_id, "review", "queued", reviewed, connection=db):
                return False
            if coordinates is not None:
                db.execute("""INSERT INTO shared_photo_places (latitude, longitude, name) VALUES (?, ?, ?)
                    ON CONFLICT (latitude, longitude) DO UPDATE SET name = excluded.name""", (*coordinates, place))
                self._queue_location_reviews(db)
            db.executemany(
                "INSERT INTO shared_photo_people VALUES (?, ?)", new_people,
            )
            removed = db.executemany(
                "DELETE FROM shared_photo_references WHERE digest = ? AND name_key != ?",
                ((digest, keys[key]) for key, digest, _ in references),
            )
            saved = db.executemany(
                """INSERT INTO shared_photo_references (name_key, digest, embedding)
                   VALUES (?, ?, ?) ON CONFLICT (digest, name_key) DO UPDATE SET embedding = excluded.embedding
                   WHERE shared_photo_references.embedding != excluded.embedding""",
                ((keys[key], digest, embedding) for key, digest, embedding in references),
            )
            if saved.rowcount or removed.rowcount:
                self._advance_revision(db)
        return True

def match_face(embedding, references):
    scores = {}
    for name, reference in references:
        score = sum(left * right for left, right in zip(embedding, reference, strict=True))
        if math.isfinite(score):
            scores[name] = max(scores.get(name, -1.0), score)
    if not scores:
        return {"name": None, "suggestion": None, "score": None}
    ranked = sorted(scores, key=scores.get, reverse=True)
    name = ranked[0]
    score = scores[name]
    runner_up = scores[ranked[1]] if len(ranked) > 1 else -1.0
    strong = score >= MIN_MATCH and score - runner_up >= MIN_MARGIN
    return {"name": name if strong else None, "suggestion": name if score >= MIN_SUGGESTION else None,
            "score": round(score, 3)}


def version(stat):
    return f"{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}"


def checked_source(agent, job):
    source = Path(job["item"])
    root = Path(agent["settings"]["source"])
    if source.resolve() != source or not source.is_relative_to(root):
        raise StalePhoto("The source is no longer at its scanned path.")
    try:
        stat = source.stat()
    except FileNotFoundError as error:
        raise StalePhoto("The source file is no longer present.") from error
    if version(stat) != job["version"]:
        raise StalePhoto("The source file changed. Its new version will be scanned separately.")
    return source, stat


def read_source(agent, job):
    source, stat = checked_source(agent, job)
    try:
        if stat.st_size > MAX_IMAGE_BYTES:
            raise ValueError("This photo is larger than the 64 MiB input limit.")
        with source.open("rb") as photo:
            data = photo.read(MAX_IMAGE_BYTES + 1)
        if len(data) != stat.st_size or version(source.stat()) != job["version"]:
            raise StalePhoto("The photo changed while it was being read.")
    except FileNotFoundError as error:
        raise StalePhoto("The source photo is no longer present.") from error
    return data


class PhotoOrganizer:
    def __init__(self, store):
        self.store = store
        self.gallery = PhotoGallery(store)
        self.model = None

    def scan(self, agent):
        root = Path(agent["settings"]["source"])
        if not root.is_dir() or root.resolve() != root:
            raise ValueError("The input folder is unavailable.")
        self.gallery.refresh_reviews(agent["id"])
        processed = self.store.photo_history(agent["settings"]["output"], root)
        cutoff = time.time() - 3

        def scan_error(error):
            raise error

        for folder, directories, files in os.walk(root, onerror=scan_error):
            folder = Path(folder)
            # Junctions on Windows can behave like ordinary directories in os.walk.
            directories[:] = [name for name in directories
                              if (folder / name).resolve() == folder / name]
            for name in files:
                path = folder / name
                if path.suffix.lower() not in MEDIA_EXTENSIONS or path.is_symlink():
                    continue
                try:
                    stat = path.stat()
                except FileNotFoundError:
                    continue
                if max(stat.st_mtime, stat.st_ctime) <= cutoff and path.is_file():
                    revision = version(stat)
                    if (photo_path_key(path), photo_version_key(revision)) not in processed:
                        yield str(path), revision

    def process(self, agent, job):
        result = job["result"]
        if job["item"] == PHOTO_PEOPLE_SYNC:
            return self.sync_people_folders(agent, result)
        if job["item"] == PHOTO_SHORTCUT_SYNC:
            return self.sync_shortcuts(agent, result)
        extension = Path(job["item"]).suffix.lower()
        keep_heif_original = extension in HEIF_EXTENSIONS
        if not keep_heif_original and result and result.get("recycle_pending"):
            return self.finish_recycling(agent, job, result)
        archive = agent["settings"]["output"]
        if self.store.has_processed_photo(archive, job["item"], version=job["version"]):
            return "skipped", {"note": "This file is in the archive’s processing history."}
        try:
            if extension in VIDEO_EXTENSIONS:
                return self.copy_video(agent, job)
            data = read_source(agent, job)
            digest = hashlib.sha256(data).hexdigest()
            if result is not None and "tags" in result:
                if digest != result["sha256"]:
                    raise StalePhoto("The photo contents changed after review.")
                if not result.get("year"):
                    previous = previous_export_directories(
                        Path(agent["settings"]["output"]), result, legacy_photo_filename(job),
                    )
                    if previous is None:
                        capture = self.photo_date(agent, job, data)
                        result = result | {"year": capture.year, "capture_date": capture.isoformat()}
                        if not visual_model(agent, job):
                            result["descriptive_tags"] = []
                if result.get("year") and not result.get("capture_date"):
                    result = result | {"capture_date": self.photo_date(agent, job, data).isoformat()}
                # A queued decision may predate a correction to the shared People gallery.
                named = self.gallery.apply_person_names(result)
                if result.get("year"):
                    result = named
                outputs, embedded_hash = self.export(agent, job, data, result, named["tags"])
                local_links = [Path(path) for path in outputs if Path(path).suffix.lower() == ".lnk"]
                if local_links and not any(Path(path).suffix.lower() == ".url" for path in outputs):
                    from onedrive_access import credential_path

                    if (sync_root := onedrive_root(Path(outputs[0]))) and credential_path(sync_root).is_file():
                        self.store.queue_photo_shortcuts(agent["id"], job["id"], {
                            "primary": outputs[0], "directories": [str(link.parent) for link in local_links],
                            "capture_date": result.get("capture_date"),
                        })
                recycling = bool(not keep_heif_original and outputs and result.get("recycle")
                                 and agent["settings"].get("recycle_originals"))
                return ("queued" if recycling else "done"), result | {
                    "outputs": outputs, "embedded_sha256": embedded_hash,
                    "linked_outputs": True, "recycle_pending": recycling,
                }

            if (self.store.completed_version(agent["id"], job["item"], digest)
                    or self.store.has_processed_photo(archive, job["item"], digest=digest)):
                return "skipped", {"note": "This photo's contents were already processed."}

            review_again = bool(result and result.get("review_again"))
            refresh = bool(result and (result.get("refresh_faces") or result.get("refresh_location")))
            revision, references = self.gallery.reference_snapshot()
            if refresh and digest != result["sha256"]:
                raise StalePhoto("The photo contents changed after it was scanned.")
            previous_faces = result["faces"] if refresh else ()
            if refresh and all("embedding" in face for face in previous_faces):
                detections = [(face["box"], face["embedding"]) for face in previous_faces]
            else:
                if self.model is None:
                    self.model = FaceModels()
                detections = self.model.faces(data)
            faces = [match_face(embedding, references) | {"box": box} for box, embedding in detections]
            result = dict(result) if refresh else {}
            result.pop("refresh_faces", None)
            result.pop("refresh_location", None)
            result.update(sha256=digest, faces=faces, reference_revision=revision)
            if not result.get("capture_date"):
                capture = self.photo_date(agent, job, data)
                result["capture_date"] = capture.isoformat()
                result["year"] = result.get("year") or capture.year
            model = visual_model(agent, job)
            keywords = result.get("suggested_tags", []) if model else []
            if model and not refresh:
                try:
                    keywords = suggest_visual_tags(data, model)
                except Exception as error:
                    result["analysis_error"] = str(error)[:500]
            if "gps_coordinates" not in result:
                result["gps_coordinates"] = photo_coordinates(data)
            if "gps_city" not in result or refresh:
                result["gps_city"] = None
                result.pop("location_error", None)
                try:
                    coordinates = result["gps_coordinates"]
                    result["gps_city"] = (self.gallery.location_from_coordinates(coordinates) if coordinates is not None
                                          else self.gallery.location_without_gps(digest))
                except (RuntimeError, ValueError, OSError) as error:
                    result["location_error"] = str(error)[:500]
            city = result["gps_city"]
            result["suggested_tags"] = keywords
            result.pop("location_leader", None)
            result.pop("location_prompt", None)
            if result["gps_coordinates"] is not None and city is None:
                leader = self.gallery.location_review_leader(job["id"], result["gps_coordinates"])
                if leader:
                    result["location_leader"] = leader
                else:
                    result["location_prompt"] = True
            if (result.get("location_prompt") or result.get("location_leader")
                    or review_again or not agent["settings"]["automatic"]
                    or any(face["name"] is None for face in faces)):
                for face, (_, embedding) in zip(faces, detections, strict=True):
                    face["embedding"] = embedding
                return ("location_wait" if result.get("location_leader") else "review"), result
            # Persist the exact decision before touching the filesystem.
            return "queued", self.gallery.apply_person_names(photo_decision(
                agent, result, [face["name"] for face in faces], keywords, city=city,
            ))
        except StalePhoto as error:
            return "skipped", {"note": str(error)}

    @staticmethod
    def photo_date(agent, job, data):
        _, stat = checked_source(agent, job)
        return capture_day(photo_capture_date(data)) or file_modified_date(stat)

    def sync_people_folders(self, agent, result):
        root = Path(agent["settings"]["output"])
        with self.store.connect() as db:
            keys, people = self.gallery._resolve_names(db, [result["preferred"]])
        person = people.get(keys[result["preferred"].casefold()])
        if person and person["name_dates"]:
            return "skipped", result | {"note": "Preserved People folders for a person with dated names."}
        preferred = person_name(self.gallery.apply_person_names({"tags": [result["preferred"]]})["tags"][0])
        old_names = set()
        for name in (result["preferred"], *result["old_names"]):
            if name != preferred:
                try:
                    old_names.add(person_name(name))
                except ValueError:
                    # Some aliases contain punctuation that was never usable as a folder name.
                    continue
        moved, skipped = consolidate_people_links(root, preferred, old_names, EXTENSIONS | {".xmp"})
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""SELECT id, result FROM jobs WHERE agent_id = ?
                AND json_array_length(json_extract(result, '$.outputs')) > 0""", (agent["id"],)).fetchall()
            for row in rows:
                exported = json.loads(row["result"])
                updated = replace_people_paths(exported["outputs"], root, preferred, old_names)
                if updated != exported["outputs"]:
                    db.execute("UPDATE jobs SET result = ? WHERE id = ?",
                               (json.dumps(exported | {"outputs": updated}), row["id"]))
        if skipped:
            raise ValueError(f"Consolidated links for {preferred}. {skipped} entries could not be verified or already have a different destination file.")
        return "done", result | {"note": f"Consolidated {moved} People links under {preferred}."}

    def sync_shortcuts(self, agent, result):
        root = Path(agent["settings"]["output"])
        primary = None
        if result.get("primary"):
            primary = Path(result["primary"])
            if not primary.is_relative_to(root) or primary.resolve() != primary or not primary.is_file():
                return "skipped", result | {"note": "The Locations photo is no longer available."}
            url = web_photo_url(primary)
            if not url:
                error = OSError("The OneDrive photo URL is pending. Retry after OneDrive finishes syncing.")
                error.retry_after = 60
                raise error
            for value in result["directories"]:
                directory = Path(value)
                local, _ = shortcut_paths(primary, directory)
                if shortcut_target(local) != primary:
                    year_name = directory.parents[1].name if len(directory.parents) > 1 else ""
                    year = int(year_name) if re.fullmatch(r"[0-9]{4}", year_name) else None
                    preferred = self.gallery.apply_person_names({
                        "tags": [directory.name], "year": year, "capture_date": result.get("capture_date"),
                    })["tags"][0]
                    directory = directory.parent / person_name(preferred)
                    local, _ = shortcut_paths(primary, directory)
                if shortcut_target(local) == primary:
                    write_shortcuts(primary, directory, url)
            message = "OneDrive shortcuts verified."
        else:
            try:
                converted, pending, unmatched = convert_people_links(root, EXTENSIONS)
            finally:
                self.update_shortcut_outputs(agent["id"], root)
            message = (f"Verified both shortcuts for {converted} People entries. "
                       f"{pending} still need a OneDrive URL. {unmatched} could not be matched to a Locations photo.")
        if primary is not None:
            self.update_shortcut_outputs(agent["id"], root, primary)
        return "done", result | {"note": message}

    def update_shortcut_outputs(self, agent_id, root, primary=None):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""SELECT id, result FROM jobs WHERE agent_id = ?
                AND json_array_length(json_extract(result, '$.outputs')) > 1
                AND (? IS NULL OR json_extract(result, '$.outputs[0]') = ?)""",
                              (agent_id, str(primary) if primary else None, str(primary) if primary else None)).fetchall()
            for row in rows:
                result = json.loads(row["result"])
                copy = Path(result["outputs"][0])
                if not copy.is_relative_to(root):
                    continue
                updated = [str(copy)]
                for value in result["outputs"][1:]:
                    path = Path(value)
                    if path.is_relative_to(root) and path.parent.parent.name == "People":
                        local, cloud = shortcut_paths(copy, path.parent)
                        if shortcut_target(local) == copy and shortcut_target(cloud) == copy:
                            updated.extend(map(str, (local, cloud)))
                            continue
                    updated.append(value)
                updated = list(dict.fromkeys(updated))
                if updated != result["outputs"]:
                    db.execute("UPDATE jobs SET result = ? WHERE id = ?",
                               (json.dumps(result | {"outputs": updated}), row["id"]))

    def copy_video(self, agent, job):
        source, stat = checked_source(agent, job)
        root = Path(agent["settings"]["output"])
        if root.resolve() != root:
            raise ValueError("The output folder points to a different location.")
        root.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=root, prefix=".video-") as temp:
            staged = Path(temp) / f"source{source.suffix.lower()}"
            digest = hashlib.sha256()
            try:
                with source.open("rb") as original, staged.open("xb") as copy:
                    while chunk := original.read(1024 * 1024):
                        copy.write(chunk)
                        digest.update(chunk)
            except FileNotFoundError as error:
                if not source.exists():
                    raise StalePhoto("The source video is no longer present.") from error
                raise
            checked_source(agent, job)
            if staged.stat().st_size != stat.st_size:
                raise StalePhoto("The video changed while it was being read.")
            source_hash = digest.hexdigest()
            if (self.store.completed_version(agent["id"], job["item"], source_hash)
                    or self.store.has_processed_photo(root, job["item"], digest=source_hash)):
                return "skipped", {"note": "This video's contents were already processed."}

            year = file_creation_year(stat)
            executable = exiftool_path()
            try:
                metadata = video_metadata(executable, staged) if executable else {}
                year = video_capture_year(metadata) or year
                prepared, city, keywords, note = tag_video(executable, metadata, staged, Path(temp) / f"tagged{staged.suffix}")
            except (ValueError, RuntimeError, OSError, SubprocessError) as error:
                prepared, city, keywords = staged, None, []
                note = f"Copied without location tags. {error}"[:500]
            checked_source(agent, job)
            os.utime(prepared, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            directory = make_year_folders(root, year) / "Videos"
            output = self.publish_video(directory, source, job["id"], prepared)

        result = {"sha256": source_hash, "outputs": [str(output)], "year": year,
                  "city": city, "descriptive_tags": keywords, "tags": []}
        if note:
            result["note"] = note
        return "done", result

    @staticmethod
    def publish_video(directory, source, job_id, prepared):
        filenames = (source.name, f"{source.stem[:60]}--{job_id}{source.suffix}")
        prepared_hash = None
        for filename in filenames:
            target = directory / filename
            if target.resolve() != target:
                raise ValueError("A video output path points to a different location.")
            if not target.exists():
                try:
                    prepared.rename(target)
                except FileExistsError:
                    pass
                else:
                    return target
            if not target.is_file() or target.stat().st_size != prepared.stat().st_size:
                continue
            if prepared_hash is None:
                with prepared.open("rb") as video:
                    prepared_hash = hashlib.file_digest(video, "sha256").digest()
            with target.open("rb") as video:
                if hashlib.file_digest(video, "sha256").digest() == prepared_hash:
                    return target
        raise ValueError(f"A video output already contains a different file: {filenames[-1]}")

    @staticmethod
    def finish_recycling(agent, job, result):
        completed = result | {"recycle_pending": False}
        if not agent["settings"].get("recycle_originals"):
            return "done", completed | {"note": "Original kept because recycling is disabled."}

        root = Path(agent["settings"]["output"])
        embedded_hash = result.get("embedded_sha256")
        expected_hash = embedded_hash or result["sha256"]
        primary = Path(result["outputs"][0]) if result.get("linked_outputs") and result["outputs"] else None
        for path in result["outputs"]:
            copy = Path(path)
            if copy.suffix.lower() in SHORTCUT_EXTENSIONS:
                if not copy.is_relative_to(root) or primary is None or shortcut_target(copy) != primary:
                    raise ValueError("An output shortcut changed before recycling the original.")
                continue
            if (not copy.is_relative_to(root) or copy.resolve() != copy
                    or hashlib.sha256(copy.read_bytes()).hexdigest() != expected_hash):
                raise ValueError("An output copy changed before recycling the original.")
            if primary is not None and not copy.samefile(primary):
                raise ValueError("An output link changed before recycling the original.")
            if not embedded_hash and (not result.get("year") or export_keywords(result)):
                # BMPs and jobs already waiting to recycle from before embedded tags.
                sidecar = copy.with_suffix(".xmp")
                if sidecar.resolve() != sidecar or sidecar.read_bytes() != keyword_sidecar(export_keywords(result)):
                    raise ValueError("The tags changed before recycling the original.")
                if primary is not None and not sidecar.samefile(primary.with_suffix(".xmp")):
                    raise ValueError("An output tag link changed before recycling the original.")

        source = Path(job["item"])
        try:
            source.stat()
        except FileNotFoundError:
            return "done", completed | {"note": "Verified copies exist. The original is no longer present."}
        try:
            data = read_source(agent, job)
        except StalePhoto as error:
            return "done", completed | {"note": f"Original kept. {error}"}
        if hashlib.sha256(data).hexdigest() != result["sha256"]:
            return "done", completed | {"note": "Original kept because its contents changed."}

        recycle_source(source)
        if source.exists():
            raise OSError("The original could not be moved to the recycle bin.")
        return "done", completed | {"source_recycled": True, "note": "Original moved to the recycle bin."}

    @staticmethod
    def export(agent, job, data, result, preferred):
        root = Path(agent["settings"]["output"])
        if root.resolve() != root:
            raise ValueError("The output folder points to a different location.")
        extension = Path(job["item"]).suffix.lower()
        keywords = export_keywords(result)
        outputs = []
        if year := result.get("year"):
            year_root = make_year_folders(root, year)
            place = city_folder_name(result["city"]) if result.get("city") else "Unknown"
            directories = [year_root / "Locations" / place]
            directories.extend(year_root / "People" / person_name(name) for name in preferred)
        else:
            # A pre-upgrade export may have published its first copy before interruption.
            filename = legacy_photo_filename(job)
            directories = previous_export_directories(root, result, filename)
            if directories is None:
                raise ValueError("Could not resume the earlier photo export.")
        converted = extension in HEIF_EXTENSIONS
        embedded = converted or extension in EMBEDDED_KEYWORDS
        copy = heif_to_jpeg(data) if converted else data
        tagged = embed_keywords(copy, keywords, omit=FOLDER_KEYWORDS if year else ()) if embedded else copy
        if converted and (capture_exif(data) != capture_exif(tagged) or photo_capture_date(data) != photo_capture_date(tagged)):
            raise ValueError("Could not preserve the capture date or GPS metadata in the JPEG copy.")
        output_hash = hashlib.sha256(tagged).hexdigest()
        sidecar = keyword_sidecar(keywords) if not embedded and (keywords or not year) else None
        primary = None
        shortcuts = bool(year and os.name == "nt" and onedrive_root(root))
        if year:
            filename = select_photo_filename(job, directories, output_hash, result["sha256"], sidecar, shortcuts)
        cloud_url = None
        for directory in dict.fromkeys(directories):
            if primary is not None and shortcuts:
                if cloud_url is None:
                    cloud_url = windows_web_url(primary) or ""
                outputs.extend(map(str, write_shortcuts(primary, directory, cloud_url)))
                continue
            target = directory / filename
            metadata = target.with_suffix(".xmp")
            if (directory.resolve() != directory or target.resolve() != target
                    or (sidecar is not None and metadata.resolve() != metadata)):
                raise ValueError("An output path points to a different location.")
            directory.mkdir(parents=True, exist_ok=True)
            current_hash = hashlib.sha256(target.read_bytes()).hexdigest() if target.exists() else None
            if current_hash not in (None, output_hash, result["sha256"]):
                raise ValueError(f"The output already contains a different file: {filename}")
            if primary is None:
                if current_hash != output_hash:
                    _, source_stat = checked_source(agent, job)
                    atomic_write(target, tagged, modified_ns=source_stat.st_mtime_ns)
                if sidecar is not None and (not metadata.exists() or metadata.read_bytes() != sidecar):
                    atomic_write(metadata, sidecar)
                primary = target
            else:
                link_output(primary, target)
                if sidecar is not None:
                    link_output(primary.with_suffix(".xmp"), metadata)
            outputs.append(str(target))
        return outputs, output_hash if embedded else None


def export_keywords(result):
    if result.get("year"):
        city = result.get("city")
        labels = {}
        for tag in (*location_keywords(city), *result["tags"], *result.get("person_aliases", [])):
            labels.setdefault(tag.casefold(), tag)
        excluded = FOLDER_KEYWORDS | ({city.casefold()} if city and "," in city else set())
        for tag in result.get("descriptive_tags", []):
            if tag.casefold() not in excluded:
                labels.setdefault(tag.casefold(), tag)
        return list(labels.values())
    labels = list(dict.fromkeys([*result["tags"], *result.get("categories", [])]))
    existing = {label.casefold() for label in labels}
    return labels + [tag for tag in result.get("descriptive_tags", []) if tag.casefold() not in existing]
