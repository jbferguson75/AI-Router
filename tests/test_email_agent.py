from datetime import datetime, timezone
import json

import httpx
import pytest

from agent_store import AgentStore
from agent_worker import process_next
from email_agent import EmailOrganizer, approve_action, mail_settings, parse_rules
from mail_providers import Gmail, Outlook
from mail_state import MAIL_KIND, MailState


def response(data):
    return httpx.Response(200, json=data)


def test_outlook_delta_uses_immutable_ids_and_resumes_from_next_link():
    seen = []
    delta = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta"

    def handle(request):
        assert 'IdType="ImmutableId"' in request.headers["Prefer"]
        assert request.headers["Authorization"] == "Bearer token"
        seen.append(request)
        if request.url.params.get("$skiptoken"):
            return response({"value": [{"id": "removed", "@removed": {}}],
                             "@odata.deltaLink": delta + "?$deltatoken=done"})
        return response({
            "value": [{"id": "recent", "receivedDateTime": "2026-12-06T12:00:00Z"},
                      {"id": "old", "receivedDateTime": "2026-11-20T12:00:00Z"}],
            "@odata.nextLink": delta + "?$skiptoken=page",
        })

    with Outlook("token", httpx.MockTransport(handle)) as provider:
        cutoff = datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp()
        ids, next_page = provider.page({}, cutoff)
        assert ids == ["recent"]
        assert next_page["more"]
        ids, cursor = provider.page(next_page, cutoff)
        assert ids == [] and not cursor["more"]
        assert seen[1].url.params["$skiptoken"] == "page"
        with pytest.raises(ValueError, match="invalid continuation"):
            provider.page({"link": "https://example.org/v1.0/other"}, cutoff)


def test_gmail_initial_scan_captures_history_first_then_paginates_and_resumes():
    requests = []

    def handle(request):
        requests.append(request.url.path)
        if request.url.path.endswith("/profile"):
            return response({"emailAddress": "me@example.com", "historyId": "23"})
        if request.url.path.endswith("/history"):
            assert request.url.params["startHistoryId"] == "23"
            return response({
                "historyId": "26",
                "history": [
                    {"messagesAdded": [{"message": {"id": "new"}}]},
                    {"labelsAdded": [{"message": {"id": "moved"}, "labelIds": ["INBOX"]},
                                     {"message": {"id": "read"}, "labelIds": ["STARRED"]}]},
                ],
            })
        assert request.url.params["labelIds"] == "INBOX"
        if request.url.params.get("pageToken") == "next":
            return response({"messages": [{"id": "second"}]})
        return response({"messages": [{"id": "first"}], "nextPageToken": "next"})

    with Gmail("token", httpx.MockTransport(handle)) as provider:
        ids, cursor = provider.page({}, 0)
        assert ids == ["first"] and cursor == {"anchor": "23", "page": "next"}
        ids, cursor = provider.page(cursor, 0)
        assert ids == ["second"] and cursor == {"history": "23"}
        ids, cursor = provider.page(cursor, 0)
        assert ids == ["new", "moved"] and cursor == {"history": "26"}
    assert requests[0].endswith("/profile")


def test_gmail_filing_adds_label_and_archives_and_trash_is_a_separate_action():
    writes = []

    def handle(request):
        if request.method == "GET" and request.url.path.endswith("/labels"):
            return response({"labels": [{"id": "Label_1", "type": "user", "name": "Receipts"}]})
        if request.method == "GET":
            return response({"labelIds": ["INBOX"]})
        writes.append((request.url.path, json.loads(request.content) if request.content else None))
        return response({})

    with Gmail("token", httpx.MockTransport(handle)) as provider:
        provider.apply("mail", "file", "Receipts")
        provider.apply("mail", "trash", "")
    assert writes == [
        ("/gmail/v1/users/me/messages/mail/modify", {"addLabelIds": ["Label_1"], "removeLabelIds": ["INBOX"]}),
        ("/gmail/v1/users/me/messages/mail/trash", None),
    ]


def test_outlook_trash_moves_to_deleted_items_with_no_delete_request():
    writes = []

    def handle(request):
        if request.method == "POST":
            writes.append((request.url.path, json.loads(request.content)))
            return response({})
        return response({"parentFolderId": "inbox", "id": request.url.path.split("/")[-1]})

    with Outlook("token", httpx.MockTransport(handle)) as provider:
        provider.apply("mail", "trash", "")
    assert writes == [("/v1.0/me/messages/mail/move", {"destinationId": "deleteditems"})]


class TestMailbox:
    __test__ = False

    def __init__(self):
        self.writes = []
        self.message = {
            "subject": "Monthly receipt", "sender": "billing@example.com", "text": "Thank you.",
            "date": "2026-12-06", "url": "", "list_id": "", "important": False, "inbox": True,
        }

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        pass

    def read_message(self, _id, _address):
        return self.message

    def apply(self, message_id, action, destination, *, protect_important=False):
        self.writes.append((message_id, action, destination))
        return "Done."

    def mime(self, _id):
        return b"Subject: Test\r\n\r\nExample"


def organizer_setup(tmp_path, monkeypatch, settings=None):
    store = AgentStore(tmp_path / "agents.sqlite3")
    settings = settings or mail_settings("outlook", 14)
    agent_id = store.create_agent(MAIL_KIND, "Mail", settings)
    organizer = EmailOrganizer(store)
    organizer.state.bind(agent_id, "account-id", "me@example.com", {"refresh_token": "test"}, 14)
    mailbox = TestMailbox()
    monkeypatch.setattr(organizer, "mailbox", lambda *args: mailbox)
    return store, organizer, agent_id, mailbox


def test_preview_and_trash_rule_require_approval_and_cursor_updates_are_idempotent(tmp_path, monkeypatch):
    settings = mail_settings("outlook", 14) | {
        "automatic": True, "rules": parse_rules("sender | example.com | trash"),
    }
    store, organizer, agent_id, mailbox = organizer_setup(tmp_path, monkeypatch, settings)
    organizer.state.save_page(agent_id, ["one", "one"], {"link": "first"})
    organizer.state.save_page(agent_id, ["one"], {"link": "next"})
    assert organizer.state.account(agent_id)["cursor"] == {"link": "next"}
    assert store.counts(agent_id) == {"queued": 1}
    templates = {MAIL_KIND: organizer}
    assert process_next(store, templates, [agent_id])
    job, = organizer.state.review(agent_id, "all")
    assert job["result"]["suggestion"] == "trash" and not mailbox.writes
    assert "text" not in job["result"]
    store.transition(job["id"], "review", "queued", approve_action(settings, job["result"], "trash"))
    assert process_next(store, templates, [agent_id])
    assert mailbox.writes == [("one", "trash", "")]


def test_action_needed_blocks_auto_filing_and_can_keep_unsubscribe_review_separate(tmp_path, monkeypatch):
    settings = mail_settings("gmail", 14) | {
        "automatic": True, "rules": parse_rules("sender | example.com | file | Receipts"),
    }
    store, organizer, agent_id, mailbox = organizer_setup(tmp_path, monkeypatch, settings)
    mailbox.message.update(text="Please reply by Friday.", list_id="<news.example.com>")
    organizer.state.save_page(agent_id, ["one"], {"history": "17"})
    assert process_next(store, {MAIL_KIND: organizer}, [agent_id])
    job, = organizer.state.review(agent_id, "action")
    assert job["result"]["suggestion"] == "keep" and not mailbox.writes
    assert organizer.state.review(agent_id, "unsubscribe")
    organizer.state.finish_unsubscribe(agent_id, "<news.example.com>")
    assert not organizer.state.review(agent_id, "unsubscribe")
    assert organizer.state.review(agent_id, "action")


def test_local_export_is_idempotent_and_keeps_mailbox_unchanged(tmp_path, monkeypatch):
    settings = mail_settings("outlook", 14) | {"export_folder": str(tmp_path / "copies")}
    store, organizer, agent_id, mailbox = organizer_setup(tmp_path, monkeypatch, settings)
    organizer.state.save_page(agent_id, ["one"], {"link": "first"})
    templates = {MAIL_KIND: organizer}
    assert process_next(store, templates, [agent_id])
    job, = organizer.state.review(agent_id, "all")
    store.transition(job["id"], "review", "queued", approve_action(settings, job["result"], "export"))
    interrupted = store.claim([agent_id])
    assert organizer.process(store.get_agent(agent_id), interrupted)[0] == "done"
    store.recover()
    assert process_next(store, templates, [agent_id])
    copy, = list((tmp_path / "copies").glob("*.eml"))
    assert copy.read_bytes() == mailbox.mime("one")
    assert not mailbox.writes
