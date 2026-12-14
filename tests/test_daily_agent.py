from contextlib import contextmanager
from datetime import date, datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from agent_store import AgentStore
from agent_worker import process_next
from daily_agent import BRIEF_VERSION, DAILY_KIND, DailyPlanner, daily_settings, day_window
from document_agent import DOCUMENT_KIND
from mail_oauth import calendar_granted, requested_scopes
from mail_providers import Gmail, MailError, Outlook
from mail_state import MAIL_KIND, MailState
from photo_agent import PHOTO_KIND


DENVER = ZoneInfo("America/Denver")
DAY = "2026-12-07"


def ready_job(store, agent_id, item, status, result):
    store.enqueue(agent_id, [(item, "test")])
    job = store.claim([agent_id])
    store.transition(job["id"], "running", status, result)
    return job["id"]


def test_schedule_queues_one_brief_and_prioritizes_it_over_existing_work(tmp_path, monkeypatch):
    store = AgentStore(tmp_path / "agents.sqlite3")
    settings = daily_settings("America/Denver", "07:00")
    planner_id = store.create_agent(DAILY_KIND, "Morning", settings)
    older = store.create_agent(PHOTO_KIND, "Photos", {})
    store.enqueue(older, [("waiting.jpg", "v1")])
    planner = DailyPlanner(store, SimpleNamespace())
    agent = store.get_agent(planner_id)

    monkeypatch.setattr("daily_agent.local_now", lambda _: datetime(2026, 12, 7, 6, 59, tzinfo=DENVER))
    assert planner.scan(agent) == ()
    monkeypatch.setattr("daily_agent.local_now", lambda _: datetime(2026, 12, 7, 7, 30, tzinfo=DENVER))
    store.enqueue(planner_id, planner.scan(agent))
    assert planner.scan(agent) == ()
    assert store.claim([older, planner_id], priority_kind=DAILY_KIND)["agent_id"] == planner_id
    store.recover()
    assert planner.state.job(planner_id, DAY)["status"] == "queued"


def test_day_window_respects_dst_in_the_planners_timezone():
    start, end = day_window(date(2026, 3, 8), DENVER)
    assert (end.timestamp() - start.timestamp()) / 3600 == 23
    start, end = day_window(date(2026, 11, 1), DENVER)
    assert (end.timestamp() - start.timestamp()) / 3600 == 25
    with pytest.raises(ValueError):
        daily_settings("Unknown/Zone", "07:00")


def test_brief_aggregates_appointments_and_attention_despite_one_calendar_error(tmp_path, monkeypatch):
    store = AgentStore(tmp_path / "agents.sqlite3")
    planner_id = store.create_agent(DAILY_KIND, "Morning", daily_settings("America/Denver", "07:00"))
    outlook = store.create_agent(MAIL_KIND, "Outlook", {"provider": "outlook"})
    gmail = store.create_agent(MAIL_KIND, "Gmail", {"provider": "gmail"})
    photos = store.create_agent(PHOTO_KIND, "Photos", {})
    papers = store.create_agent(DOCUMENT_KIND, "Documents", {})
    email_state = MailState(store)
    email_state.bind(outlook, "ms-user", "outlook@example.test", {"calendar_access": True}, 14)
    email_state.bind(gmail, "google-user", "gmail@example.test", {"calendar_access": True}, 14)
    ready_job(store, outlook, "reply", "review", {"needs_action": True, "subject": "A reply is due"})
    ready_job(store, gmail, "newsletter", "review", {"needs_action": False, "subject": "A digest"})
    ready_job(store, photos, "unknown-face.jpg", "review", {})
    ready_job(store, photos, "broken.jpg", "failed", {})
    ready_job(store, photos, "done.jpg", "done", {})
    ready_job(store, papers, "unfiled.pdf", "review", {})
    ready_job(store, papers, "busy.docx", "failed", {})
    ready_job(store, papers, "archived.txt", "done", {})

    def events(start, end):
        assert str(start) == "2026-12-07 00:00:00-07:00"
        assert str(end) == "2026-12-08 00:00:00-07:00"
        return [
            {"id": "call", "title": "Appointment", "start": "2026-12-07T17:00:00",
             "end": "2026-12-07T18:00:00", "all_day": False, "location": "Office", "url": ""},
            {"id": "conference", "title": "Conference", "start": "2026-12-07T00:00:00",
             "end": "2026-12-08T00:00:00", "all_day": True, "location": "", "url": ""},
        ]

    @contextmanager
    def mailbox(agent, _account):
        if agent["id"] == gmail:
            raise MailError(403)
        yield SimpleNamespace(calendar_events=events)

    planner = DailyPlanner(store, SimpleNamespace(state=email_state, mailbox=mailbox))
    monkeypatch.setattr("daily_agent.local_now", lambda _: datetime(2026, 12, 7, 7, 0, tzinfo=DENVER))
    store.enqueue(planner_id, [(DAY, BRIEF_VERSION)])
    assert process_next(store, {DAILY_KIND: planner}, [planner_id])
    result = planner.state.job(planner_id, DAY)["result"]
    assert result["email_count"] == 1 and result["photo_count"] == 2
    assert result["document_count"] == 2
    assert result["calendar_count"] == 2 and len(result["calendar_errors"]) == 1
    assert [item["title"] for item in result["appointments"]] == ["Conference", "Appointment"]
    assert result["appointments"][1]["start"] == "2026-12-07T10:00:00-07:00"


def test_checking_off_attention_is_local_and_resets_the_next_day(tmp_path):
    store = AgentStore(tmp_path / "agents.sqlite3")
    mail = store.create_agent(MAIL_KIND, "Mail", {"provider": "imap"})
    planner_id = store.create_agent(DAILY_KIND, "Planner", daily_settings("UTC", "07:00"))
    job_id = ready_job(store, mail, "important", "review", {"needs_action": True})
    planner = DailyPlanner(store, SimpleNamespace())
    agent = store.get_agent(planner_id)
    planner.state.set_checked(planner_id, DAY, f"mail:{job_id}", True)
    assert planner.state.attention(agent, DAY, MAIL_KIND) == ([], 0)
    assert planner.state.attention(agent, DAY, MAIL_KIND, include_checked=True)[1] == 1
    assert planner.state.attention(agent, "2026-12-08", MAIL_KIND)[1] == 1
    assert store.counts(mail) == {"review": 1}


def test_calendar_scopes_are_optional_and_check_actual_consent():
    assert "Calendars.ReadBasic" not in requested_scopes("outlook")
    assert "Calendars.ReadBasic" in requested_scopes("outlook", include_calendar=True)
    assert calendar_granted("outlook", {"scope": "Mail.ReadWrite Calendars.ReadBasic"})
    assert not calendar_granted("outlook", {"scope": "Mail.ReadWrite"})
    assert "calendar.events.owned.readonly" in requested_scopes("gmail", include_calendar=True)
    assert not calendar_granted("gmail", {"scope": "https://www.googleapis.com/auth/gmail.modify"})


def test_calendar_clients_expand_recurrences_and_follow_provider_pages():
    start, end = day_window(date.fromisoformat(DAY), ZoneInfo("UTC"))
    outlook_url = "https://graph.microsoft.com/v1.0/me/calendar/calendarView"

    def outlook_handler(request):
        assert request.method == "GET" and request.url.path.endswith("/calendarView")
        if request.url.params.get("$skiptoken"):
            return httpx.Response(200, json={"value": [
                {"id": "cancelled", "isCancelled": True},
            ]})
        assert request.url.params["startDateTime"] == start.isoformat()
        assert request.url.params["endDateTime"] == end.isoformat()
        return httpx.Response(200, json={"value": [
            {"id": "one", "subject": "Outlook event", "start": {"dateTime": "2026-12-07T11:00:00"},
             "end": {"dateTime": "2026-12-07T12:00:00"}},
        ], "@odata.nextLink": outlook_url + "?$skiptoken=page2"})

    def google_handler(request):
        assert request.method == "GET" and request.url.host == "www.googleapis.com"
        assert request.url.path == "/calendar/v3/calendars/primary/events"
        assert request.url.params["singleEvents"] == "true"
        assert request.url.params["timeMin"] == start.isoformat()
        if request.url.params.get("pageToken"):
            return httpx.Response(200, json={"items": [{"id": "cancelled", "status": "cancelled"}]})
        return httpx.Response(200, json={"items": [
            {"id": "two", "summary": "Google event", "start": {"date": "2026-12-07"},
             "end": {"date": "2026-12-08"}},
        ], "nextPageToken": "page2"})

    with Outlook("test", httpx.MockTransport(outlook_handler)) as provider:
        assert [event["title"] for event in provider.calendar_events(start, end)] == ["Outlook event"]
    with Gmail("test", httpx.MockTransport(google_handler)) as provider:
        assert [event["all_day"] for event in provider.calendar_events(start, end)] == [True]
