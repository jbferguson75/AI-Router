"""Scheduled daily briefs and live organizer attention lists."""

from datetime import date, datetime, time as clock_time, timedelta, timezone
from hashlib import sha256
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from document_agent import DOCUMENT_KIND
from mail_providers import MailError
from mail_state import MAIL_KIND
from photo_agent import PHOTO_KIND


DAILY_KIND = "daily"
BRIEF_VERSION = "daily-v1"


def daily_settings(zone, scheduled):
    try:
        ZoneInfo(zone)
        parsed = clock_time.fromisoformat(scheduled)
    except (ValueError, ZoneInfoNotFoundError) as error:
        raise ValueError("Enter an IANA timezone and a valid local time.") from error
    if parsed.tzinfo is not None:
        raise ValueError("Enter a local time without an offset.")
    return {"zone": zone, "time": parsed.isoformat(timespec="minutes")}


def local_now(settings):
    return datetime.now(ZoneInfo(settings["zone"]))


def day_window(day, zone):
    return (datetime.combine(day, clock_time.min, zone),
            datetime.combine(day + timedelta(days=1), clock_time.min, zone))


def local_event_time(value, zone):
    parsed = datetime.fromisoformat(value)
    # Outlook calendarView returns UTC unless a different zone was requested.
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(zone)


def appointment(event, source, start, end):
    if event["all_day"]:
        event_start, event_end = event["start"], event["end"]
    else:
        starts = local_event_time(event["start"], start.tzinfo)
        ends = local_event_time(event["end"], start.tzinfo)
        if ends <= start or starts >= end:
            return None
        event_start, event_end = starts.isoformat(), ends.isoformat()
    identifier = sha256(f"{source['id']}:{event['id']}:{event_start}".encode()).hexdigest()
    return {
        "key": f"calendar:{identifier}", "title": event["title"][:300],
        "start": event_start, "end": event_end, "all_day": event["all_day"],
        "location": (event["location"] or "")[:300], "source": source["name"],
        "provider": source["settings"]["provider"], "url": (event["url"] or "")[:2048],
    }


class DailyState:
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS daily_checks (
                    agent_id TEXT NOT NULL REFERENCES agents(id),
                    day TEXT NOT NULL,
                    item_key TEXT NOT NULL,
                    PRIMARY KEY (agent_id, day, item_key)
                )
            """)

    def job(self, agent_id, day):
        with self.store.connect() as db:
            row = db.execute(
                "SELECT * FROM jobs WHERE agent_id = ? AND item = ? AND version = ?",
                (agent_id, day, BRIEF_VERSION),
            ).fetchone()
        return self.store.decode_job(row) if row else None

    def refresh(self, agent_id, day):
        self.store.enqueue(agent_id, [(day, BRIEF_VERSION)])
        with self.store.connect() as db:
            db.execute(
                """UPDATE jobs SET status = 'queued', attempts = 0, available = 0, error = NULL
                   WHERE agent_id = ? AND item = ? AND version = ?
                   AND status IN ('done', 'failed', 'skipped')""",
                (agent_id, day, BRIEF_VERSION),
            )

    def checked(self, agent_id, day):
        with self.store.connect() as db:
            return {row[0] for row in db.execute(
                "SELECT item_key FROM daily_checks WHERE agent_id = ? AND day = ?", (agent_id, day),
            )}

    def set_checked(self, agent_id, day, key, checked):
        with self.store.connect() as db:
            if checked:
                db.execute(
                    "INSERT OR IGNORE INTO daily_checks SELECT id, ?, ? FROM agents WHERE id = ?",
                    (day, key, agent_id),
                )
            else:
                db.execute("DELETE FROM daily_checks WHERE agent_id = ? AND day = ? AND item_key = ?",
                           (agent_id, day, key))

    def attention(self, agent, day, kind, limit=30, include_checked=False):
        option, predicate = {
            MAIL_KIND: ("email_sources", "j.status = 'review' AND json_extract(j.result, '$.needs_action') = 1"),
            PHOTO_KIND: ("photo_sources", "j.status IN ('review', 'failed')"),
            DOCUMENT_KIND: ("document_sources", "j.status IN ('review', 'failed')"),
        }[kind]
        chosen = agent["settings"].get(option)
        if chosen == []:
            return [], 0
        query = f"""
            FROM jobs j JOIN agents a ON a.id = j.agent_id
            LEFT JOIN daily_checks c ON c.agent_id = ? AND c.day = ? AND c.item_key = ? || ':' || j.id
            WHERE a.kind = ? AND ({predicate})
        """
        args = [agent["id"], day, kind, kind]
        if not include_checked:
            query += " AND c.item_key IS NULL"
        if chosen is not None:
            query += " AND a.id IN (" + ", ".join("?" for _ in chosen) + ")"
            args.extend(chosen)
        with self.store.connect() as db:
            count = db.execute("SELECT COUNT(*) " + query, args).fetchone()[0]
            rows = db.execute(
                "SELECT j.*, a.name AS source, json_extract(a.settings, '$.provider') AS provider "
                + query + " ORDER BY j.updated DESC LIMIT ?", (*args, limit),
            )
            return [self.store.decode_job(row) for row in rows], count


class DailyPlanner:
    def __init__(self, store, email):
        self.store = store
        self.state = DailyState(store)
        self.email = email

    def scan(self, agent):
        settings = agent["settings"]
        now = local_now(settings)
        if now.time() >= clock_time.fromisoformat(settings["time"]):
            day = now.date().isoformat()
            if self.state.job(agent["id"], day) is None:
                return [(day, BRIEF_VERSION)]
        return ()

    def process(self, agent, job):
        settings = agent["settings"]
        now = local_now(settings)
        if job["item"] != now.date().isoformat():
            return "skipped", {"note": "This daily brief has passed."}
        start, end = day_window(date.fromisoformat(job["item"]), now.tzinfo)
        calendars = self.email.state.calendar_addresses()
        chosen = settings.get("calendar_sources")
        sources = [entry for entry in self.store.agents() if entry["kind"] == MAIL_KIND
                   and (entry["id"] in calendars if chosen is None else entry["id"] in chosen)]
        appointments, errors = {}, []
        for source in sources:
            account = self.email.state.account(source["id"])
            if not account or not account["credentials"].get("calendar_access"):
                errors.append(f"{source['name']} needs calendar consent.")
                continue
            try:
                with self.email.mailbox(source, account) as mailbox:
                    incomplete = False
                    for event in mailbox.calendar_events(start, end):
                        try:
                            item = appointment(event, source, start, end)
                        except (KeyError, TypeError, ValueError):
                            incomplete = True
                            continue
                        if item is not None:
                            appointments[item["key"]] = item
                    if incomplete:
                        errors.append(f"{source['name']} returned an appointment without usable details.")
            except (MailError, httpx.HTTPError, KeyError, TypeError, ValueError, OSError):
                errors.append(f"{source['name']} calendar was unavailable. Refresh today's list to retry.")
        # Sort timed events on the UTC timeline, including the repeated hour after DST ends.
        ordered = sorted(appointments.values(), key=lambda event: (
            not event["all_day"], datetime.fromisoformat(event["start"]).timestamp()
            if not event["all_day"] else 0, event["title"].casefold(),
        ))
        _, email_count = self.state.attention(agent, job["item"], MAIL_KIND, limit=0)
        _, photo_count = self.state.attention(agent, job["item"], PHOTO_KIND, limit=0)
        _, document_count = self.state.attention(agent, job["item"], DOCUMENT_KIND, limit=0)
        return "done", {
            "appointments": ordered, "calendar_errors": errors, "calendar_count": len(sources),
            "email_count": email_count, "photo_count": photo_count,
            "document_count": document_count, "generated": time.time(),
        }
