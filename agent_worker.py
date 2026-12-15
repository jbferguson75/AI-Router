"""Run enabled local agents independently of the Streamlit session."""

from itertools import islice
from pathlib import Path
import signal
import threading
import time

from agent_store import (
    AgentStore, DATA_DIR, PHOTO_DELETION_PREFIX, PHOTO_HISTORY_IMPORT, PHOTO_LOCATION_REVIEW_PREFIX, PHOTO_PEOPLE_BACKFILL_PREFIX,
    PHOTO_PEOPLE_SYNC, PHOTO_PERSON_RENAME_PREFIX,
    PHOTO_SHORTCUT_REBUILD, PHOTO_SHORTCUT_SYNC, PHOTO_VISUAL_TAG_PREFIX,
    TOOL_QUEUE_ID, WORKER_LOCK_NAME,
)
from daily_agent import DAILY_KIND, DailyPlanner
from document_agent import DOCUMENT_KIND, DocumentOrganizer
from email_agent import EmailOrganizer
from file_lock import acquire_file_lock
from mail_state import MAIL_KIND
from photo_agent import PHOTO_KIND, PhotoOrganizer
from photo_deletion import PhotoDeletionReview
from tool_progress import ToolProgress


POLL_SECONDS = 5


def scan_agents(store, templates):
    store.clear_recorded_photo_jobs()
    eligible = []
    for agent in store.agents():
        if not agent["enabled"]:
            continue
        try:
            items = iter(templates[agent["kind"]].scan(agent))
            while batch := list(islice(items, 256)):
                store.enqueue(agent["id"], batch)
        except Exception as error:
            store.set_error(agent["id"], str(error)[:500])
        else:
            store.set_error(agent["id"], None)
            eligible.append(agent["id"])
    return eligible


def process_next(store, templates, eligible):
    job = store.claim(eligible, priority_kind=DAILY_KIND, photo_maintenance=PHOTO_KIND in templates, tools=True)
    if not job:
        return False
    agent = None if job["agent_id"] == TOOL_QUEUE_ID else store.get_agent(job["agent_id"])
    deletion = job["item"].startswith(PHOTO_DELETION_PREFIX)
    if agent and not agent["enabled"] and not deletion and job["item"] not in (PHOTO_PEOPLE_SYNC, PHOTO_SHORTCUT_SYNC):
        store.transition(job["id"], "running", "queued", job["result"])
        return True
    try:
        if job["item"] == PHOTO_SHORTCUT_REBUILD:
            from rebuild_people_shortcuts import rebuild

            status, result = "done", job["result"] | rebuild(Path(job["result"]["root"]), progress=ToolProgress(store, job))
        elif job["item"].startswith(PHOTO_LOCATION_REVIEW_PREFIX):
            from photo_location_review import PhotoLocationReview

            status, result = PhotoLocationReview(store).process(job)
        elif job["item"].startswith(PHOTO_PERSON_RENAME_PREFIX):
            from photo_person_rename import PersonRename

            status, result = PersonRename(store).process(job)
        elif job["item"].startswith(PHOTO_PEOPLE_BACKFILL_PREFIX):
            from photo_people_backfill import PeopleBackfill

            status, result = PeopleBackfill(store).process(job)
        elif job["item"].startswith(PHOTO_VISUAL_TAG_PREFIX):
            from photo_visual_tag_tool import VisualTagTool

            status, result = VisualTagTool(store).process(job)
        elif job["item"] == PHOTO_HISTORY_IMPORT:
            from photo_history_import import PhotoHistoryImport

            status, result = PhotoHistoryImport(store).process(job)
        else:
            template = PhotoDeletionReview(store) if deletion else templates[agent["kind"]]
            status, result = template.process(agent, job)
    except Exception as error:
        store.fail(job, error)
    else:
        store.transition(job["id"], "running", status, result)
    return True


def main():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()

    def request_shutdown(_signum, _frame):
        stop.set()

    signal.signal(signal.SIGINT, request_shutdown)
    signal.signal(signal.SIGTERM, request_shutdown)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, request_shutdown)

    with (DATA_DIR / WORKER_LOCK_NAME).open("a+b") as lock:
        try:
            acquire_file_lock(lock, blocking=False)
        except BlockingIOError:
            # A status check can hold this lock briefly while checking an idle worker.
            if stop.wait(0.1):
                return 0
            try:
                acquire_file_lock(lock, blocking=False)
            except BlockingIOError:
                print("An agent worker is already running for this installation.")
                return 1

        store = AgentStore()
        store.recover()
        email = EmailOrganizer(store)
        templates = {
            PHOTO_KIND: PhotoOrganizer(store), MAIL_KIND: email,
            DAILY_KIND: DailyPlanner(store, email), DOCUMENT_KIND: DocumentOrganizer(store),
        }
        next_scan = time.monotonic()
        eligible = []
        while not stop.is_set():
            if time.monotonic() >= next_scan:
                eligible = scan_agents(store, templates)
                next_scan = time.monotonic() + POLL_SECONDS
            if not process_next(store, templates, eligible):
                stop.wait(0.5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
