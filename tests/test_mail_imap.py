from datetime import datetime, timezone
import imaplib
import ssl

import pytest

from agent_store import AgentStore
from email_agent import EmailOrganizer, mail_settings
from mail_imap import ImapMailbox, connection_settings, mailbox_name, parse_folder
from mail_providers import MailError
from mail_state import MAIL_KIND


RAW = (b"From: Billing <billing@example.com>\r\nSubject: Please reply\r\n"
       b"List-ID: Receipts <receipts.example.com>\r\n"
       b"List-Unsubscribe: <https://example.com/leaves>\r\n"
       b"Content-Type: text/plain; charset=utf-8\r\n\r\nPlease reply by Friday.")
CUTOFF = datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp()


class FakeImap:
    def __init__(self):
        self.calls = []
        self.validity = b"610"
        self.next_uid = b"20"
        self.ids = b"13 15"
        self.marked = b""
        self.has_message = True
        self.capabilities = b"IMAP4REV1 MOVE"
        self.date = b"06-Dec-2026 12:00:00 +0000"

    def factory(self, host, port, *, ssl_context, timeout):
        assert (host, port, timeout) == ("imap.example.com", 993, 20)
        assert ssl_context.check_hostname and ssl_context.verify_mode == ssl.CERT_REQUIRED
        return self

    def login(self, username, password):
        assert username == b'"me@example.com"' and password == 'quoted"password'
        return "OK", []

    def logout(self):
        self.calls.append(("logout",))

    def select(self, name, readonly=True):
        self.calls.append(("select", name, readonly))
        return "OK", [b"18"]

    def response(self, name):
        return name, [self.validity if name == "UIDVALIDITY" else self.next_uid]

    def capability(self):
        return "OK", [self.capabilities]

    def list(self):
        return "OK", [
            b'(\\HasNoChildren \\Trash) "/" "Deleted Messages"',
            b'(\\Archive) "/" Archive',
            (b'(\\HasNoChildren) "/" {8}', b"Receipts"),
            b'(\\HasNoChildren) "/" "Projects/&ZcWITA-"',
        ]

    def create(self, name):
        self.calls.append(("create", name))
        return "OK", []

    def uid(self, command, *args):
        self.calls.append((command, *args))
        if command == "SEARCH":
            return "OK", [self.ids]
        if command == "MOVE":
            self.has_message = False
            return "OK", []
        uid, fields = args
        if not self.has_message:
            return "OK", [None]
        meta = (b" UID " + uid.encode() + b" FLAGS (" + self.marked + b') INTERNALDATE "'
                + self.date + b'" RFC822.SIZE ' + str(len(RAW)).encode() + b")")
        if "BODY" in fields:
            # Servers can put the UID and other attributes after the body literal.
            return "OK", [(b"15 (BODY[]<0> {" + str(len(RAW)).encode() + b"}", RAW), meta]
        return "OK", [b"15 (" + meta]


@pytest.fixture
def imap():
    server = FakeImap()
    credentials = connection_settings("IMAP.EXAMPLE.COM", 993, "me@example.com", 'quoted"password')
    with ImapMailbox(credentials, CUTOFF, factory=server.factory) as mailbox:
        yield server, mailbox


def test_uid_cursor_advances_past_old_messages_and_filters_reversed_ranges(imap):
    server, mailbox = imap
    items, cursor = mailbox.page({}, CUTOFF)
    assert items == ["610:13", "610:15"]
    assert cursor["uid"] == 19
    assert ("SEARCH", None, "SINCE 30-Nov-2026") in server.calls
    server.ids = b"19"
    items, cursor = mailbox.page(cursor, CUTOFF)
    assert items == [] and cursor["uid"] == 19
    assert ("SEARCH", None, "UID 20:*") in server.calls

    server.validity, server.next_uid, server.ids = b"611", b"3", b"1 2"
    items, cursor = mailbox.page(cursor, CUTOFF)
    assert items == ["611:1", "611:2"] and cursor["uid"] == 2
    with pytest.raises(MailError):
        mailbox.read_message("610:15", "")
    assert not any(call[0] == "FETCH" for call in server.calls)


def test_backfill_pages_keep_remaining_uids_and_skip_irrelevant_metadata(imap):
    server, mailbox = imap
    server.ids = b" ".join(str(i).encode() for i in range(1, 61))
    server.next_uid = b"100"
    values, cursor = mailbox.page({}, CUTOFF)
    assert len(values) == 50 and cursor["uid"] == 50 and cursor["more"]
    values, cursor = mailbox.page(cursor, CUTOFF)
    assert values == [f"610:{value}" for value in range(51, 61)]
    assert cursor["uid"] == 99 and not cursor["more"]


def test_reads_and_exports_use_peek_and_honor_precise_received_cutoff(imap):
    server, mailbox = imap
    server.marked = b"\\Flagged"
    message = mailbox.read_message("610:15", "me@example.com")
    assert message["sender"] == "billing@example.com"
    assert message["inbox"] and message["important"]
    assert message["list_id"] == "<receipts.example.com>"
    assert message["text"] == "Please reply by Friday."
    assert mailbox.mime("610:15") == RAW
    actions = [call for call in server.calls if call[0] == "FETCH"]
    assert any("BODY.PEEK[]<0.65536>" in call[-1] for call in actions)
    assert any("RFC822.SIZE" in call[-1] for call in actions)
    assert all(call[-1] is True for call in server.calls if call[0] == "select")
    server.date = b"30-Nov-2026 23:59:59 +0000"
    assert not mailbox.read_message("610:15", "")["inbox"]


def test_trash_uses_native_move_and_retry_does_not_repeat_it(imap):
    server, mailbox = imap
    assert "Trash folder" in mailbox.apply("610:15", "trash", "")
    assert "outside the Inbox" in mailbox.apply("610:15", "trash", "")
    assert [call for call in server.calls if call[0] == "MOVE"] == [
        ("MOVE", "15", b'"Deleted Messages"'),
    ]


def test_important_messages_and_servers_without_move_do_not_write(imap):
    server, mailbox = imap
    server.marked = b"\\Flagged"
    assert mailbox.apply("610:15", "file", "Receipts", protect_important=True) is None
    server.marked = b""
    with pytest.raises(ValueError, match="cannot file messages in Trash"):
        mailbox.apply("610:15", "file", "Deleted Messages", protect_important=True)
    server.capabilities = b"IMAP4REV1 UIDPLUS"
    with pytest.raises(ValueError, match="requires MOVE"):
        mailbox.apply("610:15", "trash", "")
    assert not any(call[0] in {"MOVE", "STORE", "EXPUNGE", "create"} for call in server.calls)


def test_imap_folder_encoding_and_connection_validation():
    assert mailbox_name("R&D/旅行") == b"R&-D/&ZcWITA-"
    assert parse_folder(rb'(\HasNoChildren) "/" "A \"quote\""') == (b'A "quote"', {b"\\hasnochildren"})
    with pytest.raises(ValueError):
        connection_settings("https://imap.example.com", 993, "user", "password")
    with pytest.raises(ValueError):
        connection_settings("imap.example.com", 993, "user\r\n", "password\r\n")


def test_worker_uses_configured_imap_connection_without_a_token_exchange(tmp_path, monkeypatch):
    settings = mail_settings("imap", 14)
    store = AgentStore(tmp_path / "agents.sqlite3")
    agent_id = store.create_agent(MAIL_KIND, "Inbox", settings)
    organizer = EmailOrganizer(store)
    credentials = connection_settings("imap.example.com", 993, "me@example.com", 'quoted"password')
    organizer.state.bind(agent_id, "mailbox", "me@example.com", credentials, 14)
    account = organizer.state.account(agent_id)
    server = FakeImap()
    monkeypatch.setattr(imaplib, "IMAP4_SSL", server.factory)

    def unexpected(*_args):
        raise AssertionError("IMAP attempted OAuth")

    monkeypatch.setattr("email_agent.exchange_token", unexpected)
    with organizer.mailbox(store.get_agent(agent_id), account) as mailbox:
        assert mailbox.identity() == ("imap.example.com:993:me@example.com", "me@example.com")
