"""Add visual keywords to a folder of photos using a local Ollama vision model."""

import argparse
from contextlib import closing
from hashlib import file_digest, sha256
from pathlib import Path
import sqlite3
import sys

import httpx

from agent_store import DATA_DIR
from file_lock import acquire_file_lock
from photo_agent import EMBEDDED_KEYWORDS, MAX_IMAGE_BYTES, atomic_write, embed_keywords, photo_settings, version
from photo_subjects import suggest_visual_tags


def existing_hash(path):
    with path.open("rb") as photo:
        return file_digest(photo, "sha256").hexdigest()


def tag_folder(source, model, state_dir, *, output=None, limit=None):
    source = source.expanduser().resolve()
    if not source.is_dir():
        raise ValueError("Choose an existing photo folder.")
    if output is not None:
        output = Path(photo_settings(str(source), str(output))["output"])
        output.mkdir(parents=True, exist_ok=True)

    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / "photo_backlog.lock").open("a+b") as lock:
        acquire_file_lock(lock, blocking=False)
        with closing(sqlite3.connect(state_dir / "photo_backlog.sqlite3")) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS tagged (
                    source TEXT NOT NULL, destination TEXT NOT NULL, model TEXT NOT NULL,
                    source_hash TEXT NOT NULL, destination_hash TEXT NOT NULL,
                    PRIMARY KEY (source, destination)
                )
            """)
            return tag_files(source, model, db, output, limit)


def tag_files(source, model, db, output, limit):
    completed = 0
    for path in sorted(source.iterdir(), key=lambda item: item.name.casefold()):
        if path.suffix.lower() not in EMBEDDED_KEYWORDS or not path.is_file() or path.resolve() != path:
            continue
        target = output / path.name if output is not None else path
        if target.resolve() != target:
            print(f"Skipped {path.name} because the destination points elsewhere.")
            continue
        before = path.stat()
        if before.st_size > MAX_IMAGE_BYTES:
            print(f"Skipped {path.name} because it exceeds the 64 MiB photo limit.")
            continue
        if output is None and before.st_nlink > 1:
            print(f"Skipped {path.name} to preserve its hard links. Use --output for a tagged copy.")
            continue

        with path.open("rb") as photo:
            data = photo.read(MAX_IMAGE_BYTES + 1)
        if len(data) != before.st_size or version(path.stat()) != version(before):
            print(f"Skipped {path.name} because it changed while being read.")
            continue
        source_hash = sha256(data).hexdigest()
        key = (str(path), str(target))
        recorded = db.execute(
            "SELECT model, source_hash, destination_hash FROM tagged WHERE source = ? AND destination = ?", key,
        ).fetchone()
        target_hash = source_hash
        if output is not None:
            target_hash = None
            if target.exists():
                if not recorded or not target.is_file() or target.stat().st_nlink > 1:
                    print(f"Skipped {path.name} because the output file already exists.")
                    continue
                target_hash = existing_hash(target)
                if target_hash != recorded[2]:
                    print(f"Skipped {path.name} because the output file changed.")
                    continue
        if recorded == (model, source_hash, target_hash):
            continue
        if limit is not None and completed >= limit:
            break

        print(f"Analyzing {path.name}", flush=True)
        tags = suggest_visual_tags(data, model)
        tagged = embed_keywords(data, tags) if tags else data
        destination_hash = sha256(tagged).hexdigest()
        current = path.stat()
        if version(current) != version(before) or path.resolve() != path or (output is None and current.st_nlink > 1):
            print(f"Skipped {path.name} because it changed while being analyzed.")
            continue
        if output is not None and output_changed(target, target_hash):
            print(f"Skipped {path.name} because the output changed while it was being analyzed.")
            continue
        if destination_hash != target_hash:
            atomic_write(target, tagged)
        with db:
            db.execute(
                """INSERT INTO tagged VALUES (?, ?, ?, ?, ?) ON CONFLICT(source, destination) DO UPDATE SET
                   model = excluded.model, source_hash = excluded.source_hash, destination_hash = excluded.destination_hash""",
                (*key, model, source_hash if output is not None else destination_hash, destination_hash),
            )
        completed += 1
        print(f"{path.name} · {len(tags)} suggested keywords")
    return completed


def output_changed(target, previous_hash):
    if target.resolve() != target:
        return True
    if not target.exists():
        return previous_hash is not None
    return (previous_hash is None or not target.is_file() or target.stat().st_nlink > 1
            or existing_hash(target) != previous_hash)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="Folder containing the photos to tag")
    parser.add_argument("--model", required=True, help="Name of an installed local Ollama vision model")
    parser.add_argument("--output", type=Path, help="Write tagged copies to a separate folder instead of updating originals")
    parser.add_argument("--limit", type=int, help="Process at most this many photos on this run")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    try:
        completed = tag_folder(args.folder, args.model, DATA_DIR, output=args.output, limit=args.limit)
    except (OSError, RuntimeError, ValueError, KeyError, httpx.HTTPError) as error:
        print(f"Photo tagging stopped: {error}", file=sys.stderr)
        return 1
    print(f"Processed {completed} photos this run.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
