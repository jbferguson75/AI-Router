"""IMAP over TLS with UID-based Inbox tracking and native MOVE."""

import base64
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
import imaplib
from ipaddress import ip_address
import re
import ssl

from mail_providers import MAX_ARCHIVE_BYTES, MailError, html_text, list_id


MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
PREVIEW_BYTES = 65536
PAGE_SIZE = 50
INTERNAL_DATE = re.compile(
    rb'\bINTERNALDATE "\s*(\d{1,2})-([A-Za-z]{3})-(\d{4}) (\d{2}:\d{2}:\d{2}) ([+-]\d{4})"'
)
LIST_ITEM = re.compile(rb'^\(([^)]*)\)\s+(?:"(?:\\.|[^"\\])*"|NIL)(?:\s+(.*))?$', re.I)
UID = re.compile(rb"\bUID (\d+)\b")
SIZE = re.compile(rb"\bRFC822\.SIZE (\d+)\b")
FETCH_START = re.compile(rb"^\d+ \(")


def connection_settings(host, port, username, password):
    host, username = host.strip().rstrip("."), username.strip()
    try:
        host = ip_address(host).compressed
    except ValueError:
        host = host.encode("idna").decode("ascii").lower()
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host):
            raise ValueError("Enter an IMAP hostname, without a URL scheme or path.")
    if not 1 <= port <= 65535 or not username or not password:
        raise ValueError("Enter an IMAP port, username, and app password.")
    for credential in (username, password):
        if any(not 32 <= ord(char) <= 126 for char in credential):
            raise ValueError("This IMAP sign-in supports printable ASCII usernames and passwords.")
    return {"host": host, "port": port, "username": username, "password": password}


def quoted(value):
    if any(byte < 32 or byte == 127 for byte in value):
        raise ValueError("This IMAP name contains a control character.")
    return b'"' + value.replace(b"\\", b"\\\\").replace(b'"', b'\\"') + b'"'


def mailbox_name(value):
    # IMAP4rev1 uses modified UTF-7, with ASCII ampersands escaped separately.
    parts = []
    for part in re.findall(r"[\x20-\x7e]+|[^\x20-\x7e]+", value):
        if part.isascii() and all(32 <= ord(char) <= 126 for char in part):
            parts.append(part.replace("&", "&-").encode("ascii"))
        else:
            if any(ord(char) < 32 or ord(char) == 127 for char in part):
                raise ValueError("This IMAP folder name contains a control character.")
            encoded = base64.b64encode(part.encode("utf-16-be")).rstrip(b"=").replace(b"/", b",")
            parts.append(b"&" + encoded + b"-")
    return b"".join(parts)


def parse_folder(row):
    prefix, literal = row if isinstance(row, tuple) else (row, None)
    match = LIST_ITEM.fullmatch(prefix or b"")
    if not match:
        return None
    flags = frozenset(match[1].lower().split())
    if flags.intersection({b"\\noselect", b"\\nonexistent"}):
        return None
    if literal is not None:
        return literal, flags
    name = match[2]
    if not name:
        return None
    if name.startswith(b'"') and name.endswith(b'"'):
        name = re.sub(rb"\\(.)", rb"\1", name[1:-1])
    return name, flags


def internal_date(attributes):
    match = INTERNAL_DATE.search(attributes)
    if not match:
        raise ValueError("The IMAP server did not return a message date.")
    day, month, year, clock, offset = [part.decode("ascii") for part in match.groups()]
    number = MONTHS.index(month.title()) + 1
    return datetime.fromisoformat(f"{year}-{number:02d}-{int(day):02d}T{clock}{offset}")


def flags(attributes):
    return {flag.lower() for flag in imaplib.ParseFlags(attributes)}


def message_text(data):
    message = BytesParser(policy=policy.default).parsebytes(data)
    body = message.get_body(preferencelist=("plain", "html"))
    text = ""
    if body is not None:
        try:
            text = body.get_content()
        except (LookupError, UnicodeError):
            text = (body.get_payload(decode=True) or b"").decode("utf-8", errors="replace")
        if not isinstance(text, str):
            text = ""
        if body.get_content_type() == "text/html":
            text = html_text(text)
    return message, text[:9000]


class ImapMailbox:
    def __init__(self, credentials, cutoff, factory=None):
        self.credentials = credentials
        self.cutoff = cutoff
        self.factory = factory or imaplib.IMAP4_SSL
        self.connection = None

    def __enter__(self):
        credentials = self.credentials
        try:
            self.connection = self.factory(
                credentials["host"], credentials["port"],
                ssl_context=ssl.create_default_context(), timeout=20,
            )
        except imaplib.IMAP4.error as error:
            raise ValueError("The server could not open an IMAP session.") from error
        try:
            # imaplib quotes the password itself, but the username must be quoted here.
            self.connection.login(quoted(credentials["username"].encode("ascii")), credentials["password"])
        except (imaplib.IMAP4.error, OSError) as error:
            self.__exit__()
            raise ValueError("IMAP sign-in failed. Check the username and app password.") from error
        return self

    def __exit__(self, *_exc):
        if self.connection is not None:
            with suppress(imaplib.IMAP4.error, OSError):
                self.connection.logout()

    def command(self, operation, *args, **kwargs):
        try:
            status, data = getattr(self.connection, operation)(*args, **kwargs)
        except imaplib.IMAP4.error as error:
            raise ValueError(f"The server could not complete IMAP {operation.upper()}.") from error
        if status != "OK":
            raise ValueError(f"The server rejected IMAP {operation.upper()}.")
        return data

    def select_inbox(self, *, readonly=True):
        self.command("select", "INBOX", readonly=readonly)
        _, values = self.connection.response("UIDVALIDITY")
        if not values or not values[-1] or not values[-1].isdigit() or int(values[-1]) == 0:
            raise ValueError("The server did not return a valid Inbox UIDVALIDITY.")
        return int(values[-1])

    def identity(self):
        self.select_inbox()
        credentials = self.credentials
        identity = f"{credentials['host']}:{credentials['port']}:{credentials['username']}"
        return identity, credentials["username"]

    def page(self, cursor, cutoff):
        validity = self.select_inbox()
        _, next_values = self.connection.response("UIDNEXT")
        high_water = int(next_values[-1]) - 1 if next_values and next_values[-1] and next_values[-1].isdigit() else 0
        unchanged = cursor.get("validity") == validity
        latest = cursor.get("uid", 0) if unchanged else 0
        if unchanged and latest >= 4294967295:
            return [], {"validity": validity, "uid": latest}
        if unchanged and (latest or not cursor.get("bootstrap")):
            criterion = f"UID {latest + 1}:*"
        else:
            # SINCE tests a calendar date in the server's timezone. The precise
            # timestamp is checked on fetch, so include a day for offset differences.
            earliest = datetime.fromtimestamp(cutoff, timezone.utc) - timedelta(days=1)
            criterion = f"SINCE {earliest.day}-{MONTHS[earliest.month - 1]}-{earliest.year}"
        data = self.command("uid", "SEARCH", None, criterion)
        ids = sorted({int(value) for line in data if line
                      for value in line.split() if value.isdigit() and int(value) > latest})
        page = ids[:PAGE_SIZE]
        more = len(ids) > len(page)
        scanned = page[-1] if page else latest
        return [f"{validity}:{uid}" for uid in page], {
            "validity": validity, "uid": scanned if more else max(scanned, high_water),
            "more": more, "bootstrap": not scanned and not high_water,
        }

    def select_message(self, item, *, readonly=True):
        validity, uid = item.split(":", 1)
        if not validity.isdecimal() or not uid.isdecimal():
            raise ValueError("Invalid IMAP message identifier.")
        if self.select_inbox(readonly=readonly) != int(validity):
            raise MailError(404)
        return uid

    def fetch(self, uid, fields):
        data = self.command("uid", "FETCH", uid, fields)
        messages = []
        for record in data:
            prefix, literal = record if isinstance(record, tuple) else (record, None)
            if not prefix:
                continue
            if FETCH_START.match(prefix):
                messages.append((prefix, literal))
            elif messages:
                attributes, previous = messages[-1]
                messages[-1] = attributes + b" " + prefix, literal if literal is not None else previous
        for attributes, literal in messages:
            match = UID.search(attributes)
            if match and match[1] == uid.encode("ascii"):
                return attributes, literal
        raise MailError(404)

    def read_message(self, item, _address):
        uid = self.select_message(item)
        attributes, data = self.fetch(uid, f"(UID FLAGS INTERNALDATE BODY.PEEK[]<0.{PREVIEW_BYTES}>)")
        if data is None:
            raise ValueError("The IMAP server did not return a message preview.")
        received = internal_date(attributes)
        message, text = message_text(data)
        sender = parseaddr(str(message.get("From", "")))[1]
        headers = {name.lower(): str(value) for name, value in message.items()}
        marked = flags(attributes)
        return {
            "subject": str(message.get("Subject", "")) or "(No subject)", "sender": sender,
            "text": text, "date": received.isoformat(), "url": "",
            "inbox": b"\\deleted" not in marked and received.timestamp() >= self.cutoff,
            "important": bool(marked.intersection({b"\\flagged", b"$important"})),
            "list_id": list_id(headers, sender),
        }

    def destination(self, action, name, automatic):
        special = {"archive": (b"\\archive", "Archive"), "trash": (b"\\trash", "Trash")}
        preferred, default = special.get(action, (None, name))
        fallback = mailbox_name(default)
        if not fallback or fallback.lower() == b"inbox":
            raise ValueError("Choose a folder other than INBOX.")
        folders = [folder for row in self.command("list") if (folder := parse_folder(row))]
        target = next((folder for folder in folders if preferred and preferred in folder[1]), None)
        if target is None:
            target = next((folder for folder in folders if folder[0] == fallback), None)
        if target is None and preferred:
            aliases = {fallback.lower(), b"deleted items", b"deleted messages"} if action == "trash" else {b"archive"}
            target = next((folder for folder in folders
                           if re.split(rb"[/\.]", folder[0].lower())[-1] in aliases), None)
        target_name, attributes = target or (fallback, frozenset())
        if target_name.lower() == b"inbox":
            raise ValueError("Choose a folder other than INBOX.")
        leaf = re.split(rb"[/\.]", target_name.lower())[-1]
        if automatic and (attributes.intersection({b"\\trash", b"\\junk"})
                          or leaf in {b"trash", b"deleted items", b"deleted messages", b"junk", b"junk email", b"spam"}):
            raise ValueError("Automatic rules cannot file messages in Trash or Junk.")
        if target is None:
            self.command("create", quoted(target_name))
        return quoted(target_name)

    def apply(self, item, action, destination, *, protect_important=False):
        capabilities = {part.upper() for line in self.command("capability") if line for part in line.split()}
        if not capabilities.intersection({b"MOVE", b"IMAP4REV2"}):
            raise ValueError("This IMAP server requires MOVE support for filing or moving to Trash.")
        uid = self.select_message(item, readonly=False)
        try:
            attributes, _ = self.fetch(uid, "(UID FLAGS)")
        except MailError as error:
            if error.status == 404:
                return "Already outside the Inbox. No mailbox change was applied."
            raise
        marked = flags(attributes)
        if b"\\deleted" in marked:
            return "Already marked for deletion. No mailbox change was applied."
        if protect_important and marked.intersection({b"\\flagged", b"$important"}):
            return None
        target = self.destination(action, destination, protect_important)
        self.command("uid", "MOVE", uid, target)
        return "Moved to the IMAP Trash folder." if action == "trash" else "Filed in the IMAP mailbox."

    def mime(self, item):
        uid = self.select_message(item)
        attributes, _ = self.fetch(uid, "(UID RFC822.SIZE)")
        size = SIZE.search(attributes)
        if not size or not 0 < int(size[1]) <= MAX_ARCHIVE_BYTES:
            raise ValueError("The IMAP message is empty or exceeds the local export size limit.")
        _, data = self.fetch(uid, f"(UID BODY.PEEK[]<0.{int(size[1]) + 1}>)")
        if data is None or len(data) != int(size[1]):
            raise ValueError("The IMAP server returned an incomplete message.")
        return data
