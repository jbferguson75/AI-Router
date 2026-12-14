"""Normalize personal Outlook and Gmail inboxes behind one organizer interface."""

import base64
from datetime import datetime, timezone
from email.utils import parseaddr
from html.parser import HTMLParser
import json
import re
from urllib.parse import quote, urlsplit

import httpx


MAX_ARCHIVE_BYTES = 64 * 1024 * 1024


class MailError(Exception):
    def __init__(self, status, retry_after=None):
        self.status = status
        self.retry_after = int(retry_after) if retry_after and retry_after.isdecimal() else None
        super().__init__(f"The mailbox provider returned HTTP {status}.")


class TextOnly(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def html_text(value):
    parser = TextOnly()
    parser.feed(value)
    return " ".join(" ".join(parser.parts).split())


def decode_bytes(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def segment(value):
    return quote(value, safe="")


def list_id(headers, sender):
    # The app only links to the original message in the mailbox, never to header URLs.
    if not headers.get("list-unsubscribe"):
        return ""
    value = (headers.get("list-id") or sender).strip().casefold()
    identifier = re.search(r"<[^<>]+>", value)
    return (identifier.group() if identifier else value)[:250]


class Mailbox:
    endpoint = ""
    version_path = ""
    extra_headers = {}

    def __init__(self, access_token, transport=None):
        self.access_token = access_token
        self.transport = transport
        self.client = httpx.Client(
            headers={"Authorization": f"Bearer {access_token}"} | self.extra_headers,
            timeout=20, follow_redirects=False, trust_env=False, transport=transport,
        )

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.client.close()

    def url(self, path):
        if path.startswith("/") and not path.startswith("//"):
            path = self.endpoint + self.version_path + path
        parsed = urlsplit(path)
        if (f"{parsed.scheme}://{parsed.netloc}" != self.endpoint
                or not parsed.path.startswith(self.version_path + "/")):
            raise ValueError("The mailbox provider returned an invalid continuation URL.")
        return path

    def request(self, method, path, **kwargs):
        response = self.client.request(method, self.url(path), **kwargs)
        if not response.is_success:
            raise MailError(response.status_code, response.headers.get("Retry-After"))
        return response

    def download(self, path, maximum, **kwargs):
        data = bytearray()
        with self.client.stream("GET", self.url(path), **kwargs) as response:
            if not response.is_success:
                raise MailError(response.status_code, response.headers.get("Retry-After"))
            for chunk in response.iter_bytes(chunk_size=65536):
                if len(data) + len(chunk) > maximum:
                    raise ValueError("This message exceeds the local export size limit.")
                data.extend(chunk)
        return bytes(data)

    def get(self, path, params=None):
        return self.request("GET", path, params=params).json()

    def post(self, path, body=None):
        return self.request("POST", path, json=body).json()


class Outlook(Mailbox):
    endpoint = "https://graph.microsoft.com"
    version_path = "/v1.0"
    extra_headers = {"Prefer": 'IdType="ImmutableId", outlook.body-content-type="text"'}

    def identity(self):
        profile = self.get("/me", {"$select": "id,mail,userPrincipalName"})
        return profile["id"], profile.get("mail") or profile["userPrincipalName"]

    def calendar_events(self, start, end):
        link = "/me/calendar/calendarView"
        params = {
            "startDateTime": start.isoformat(), "endDateTime": end.isoformat(), "$top": 100,
            "$select": "id,subject,start,end,isAllDay,isCancelled,location,webLink",
        }
        while link:
            page = self.get(link, params)
            for event in page.get("value", []):
                if not event.get("isCancelled"):
                    yield {
                        "id": event["id"], "title": event.get("subject") or "(Untitled appointment)",
                        "start": event["start"]["dateTime"], "end": event["end"]["dateTime"],
                        "all_day": bool(event.get("isAllDay")),
                        "location": (event.get("location") or {}).get("displayName", ""),
                        "url": event.get("webLink", ""),
                    }
            link, params = page.get("@odata.nextLink"), None

    def page(self, cursor, cutoff):
        link = cursor.get("link")
        delta = "/me/mailFolders/inbox/messages/delta"
        params = {"$select": "id,receivedDateTime", "$top": 50} if not link else None
        try:
            data = self.get(link or delta, params)
        except MailError as error:
            if link and error.status == 410:
                return [], {}
            raise
        since = datetime.fromtimestamp(cutoff, timezone.utc)
        ids = []
        for record in data.get("value", []):
            if "@removed" in record:
                continue
            received = record.get("receivedDateTime")
            if received is None or datetime.fromisoformat(received.replace("Z", "+00:00")) >= since:
                ids.append(record["id"])
        next_page = data.get("@odata.nextLink")
        return ids, {"link": next_page or data["@odata.deltaLink"], "more": bool(next_page)}

    def inbox(self):
        return self.get("/me/mailFolders/inbox", {"$select": "id"})["id"]

    def read_message(self, message_id, _address):
        path = f"/me/messages/{segment(message_id)}"
        data = self.get(path, {
            "$select": "subject,from,bodyPreview,body,receivedDateTime,importance,flag,"
                       "internetMessageHeaders,webLink,parentFolderId",
        })
        sender = data.get("from", {}).get("emailAddress", {}).get("address", "")
        headers = {header["name"].casefold(): header["value"]
                   for header in data.get("internetMessageHeaders", [])}
        body = data.get("body") or {}
        content = body.get("content") or data.get("bodyPreview", "")
        if body.get("contentType", "").casefold() == "html":
            content = html_text(content)
        return {
            "subject": data.get("subject") or "(No subject)", "sender": sender,
            "text": content[:9000], "date": data.get("receivedDateTime", ""),
            "url": data.get("webLink", ""), "inbox": data["parentFolderId"] == self.inbox(),
            "important": data.get("importance") == "high"
                         or data.get("flag", {}).get("flagStatus") == "flagged",
            "list_id": list_id(headers, sender),
        }

    def destination(self, name):
        link = "/me/mailFolders"
        params = {"$select": "id,displayName"}
        while link:
            data = self.get(link, params)
            for folder in data.get("value", []):
                if folder["displayName"].casefold() == name.casefold():
                    return folder["id"]
            link, params = data.get("@odata.nextLink"), None
        return self.post("/me/mailFolders", {"displayName": name})["id"]

    def apply(self, message_id, action, destination, *, protect_important=False):
        path = f"/me/messages/{segment(message_id)}"
        message = self.get(path, {"$select": "parentFolderId,importance,flag"})
        current = message["parentFolderId"]
        inbox = self.inbox()
        if current != inbox:
            return "Already outside the Inbox. No mailbox change was applied."
        if protect_important and (message.get("importance") == "high"
                                  or message.get("flag", {}).get("flagStatus") == "flagged"):
            return None
        if action in {"archive", "trash"}:
            folder = "deleteditems" if action == "trash" else "archive"
            target = self.get(f"/me/mailFolders/{folder}", {"$select": "id"})["id"]
        else:
            target = self.destination(destination)
        if target == inbox:
            return "The destination is the Inbox. No mailbox change was applied."
        if protect_important and action in {"file", "save"}:
            restricted = {self.get(f"/me/mailFolders/{folder}", {"$select": "id"})["id"]
                          for folder in ("deleteditems", "junkemail")}
            if target in restricted:
                raise ValueError("Automatic rules cannot file messages in Deleted Items or Junk Email.")
        self.post(path + "/move", {"destinationId": target})
        return "Moved to Deleted Items." if action == "trash" else "Filed in Outlook."

    def mime(self, message_id):
        return self.download(f"/me/messages/{segment(message_id)}/$value", MAX_ARCHIVE_BYTES)


def gmail_content(payload):
    kind = payload.get("mimeType", "")
    if payload.get("filename"):
        return "", ""
    body = payload.get("body", {}).get("data")
    if kind in {"text/plain", "text/html"} and body:
        text = decode_bytes(body).decode("utf-8", errors="replace")
        return (text, "") if kind == "text/plain" else ("", html_text(text))
    plain_parts, html_parts = [], []
    for part in payload.get("parts", []):
        plain, html = gmail_content(part)
        plain_parts.append(plain)
        html_parts.append(html)
    return "\n".join(filter(None, plain_parts)), "\n".join(filter(None, html_parts))


class Gmail(Mailbox):
    endpoint = "https://gmail.googleapis.com"
    version_path = "/gmail/v1"

    def profile(self):
        return self.get("/users/me/profile")

    def identity(self):
        address = self.profile()["emailAddress"]
        return address.casefold(), address

    def calendar_events(self, start, end):
        with GoogleCalendar(self.access_token, self.transport) as calendar:
            yield from calendar.events(start, end)

    def page(self, cursor, cutoff):
        if "history" not in cursor:
            anchor = cursor.get("anchor") or self.profile()["historyId"]
            params = {"labelIds": "INBOX", "q": f"after:{int(cutoff)}", "maxResults": 50}
            if cursor.get("page"):
                params["pageToken"] = cursor["page"]
            data = self.get("/users/me/messages", params)
            page = data.get("nextPageToken")
            next_cursor = {"anchor": anchor, "page": page} if page else {"history": anchor}
            return [message["id"] for message in data.get("messages", [])], next_cursor

        params = [
            ("startHistoryId", cursor["history"]), ("maxResults", "100"),
            ("historyTypes", "messageAdded"), ("historyTypes", "labelAdded"),
        ]
        if cursor.get("page"):
            params.append(("pageToken", cursor["page"]))
        try:
            data = self.get("/users/me/history", params)
        except MailError as error:
            if error.status == 404:
                return [], {}
            raise
        ids = []
        for change in data.get("history", []):
            ids.extend(event["message"]["id"] for event in change.get("messagesAdded", []))
            ids.extend(event["message"]["id"] for event in change.get("labelsAdded", [])
                       if "INBOX" in event.get("labelIds", []))
        page = data.get("nextPageToken")
        return ids, ({"history": cursor["history"], "page": page}
                     if page else {"history": data["historyId"]})

    def read_message(self, message_id, address):
        data = self.get(f"/users/me/messages/{segment(message_id)}", {"format": "full"})
        payload = data.get("payload", {})
        headers = {header["name"].casefold(): header["value"] for header in payload.get("headers", [])}
        plain, html = gmail_content(payload)
        sender = parseaddr(headers.get("from", ""))[1]
        labels = set(data.get("labelIds", []))
        return {
            "subject": headers.get("subject") or "(No subject)", "sender": sender,
            "text": (plain or html or data.get("snippet", ""))[:9000],
            "date": headers.get("date", ""),
            "inbox": "INBOX" in labels and not labels.intersection({"TRASH", "SPAM", "DRAFT"}),
            "important": bool(labels.intersection({"IMPORTANT", "STARRED"})),
            "url": f"https://mail.google.com/mail/u/{segment(address)}/#all/{segment(data['threadId'])}",
            "list_id": list_id(headers, sender),
        }

    def destination(self, name):
        labels = self.get("/users/me/labels").get("labels", [])
        for label in labels:
            if label.get("type") == "user" and label["name"].casefold() == name.casefold():
                return label["id"]
        return self.post("/users/me/labels", {"name": name})["id"]

    def apply(self, message_id, action, destination, *, protect_important=False):
        path = f"/users/me/messages/{segment(message_id)}"
        labels = set(self.get(path, {"format": "minimal"}).get("labelIds", []))
        if "INBOX" not in labels or labels.intersection({"TRASH", "SPAM", "DRAFT"}):
            return "Already outside the Inbox. No mailbox change was applied."
        if protect_important and labels.intersection({"IMPORTANT", "STARRED"}):
            return None
        if action == "trash":
            self.post(path + "/trash")
            return "Moved to Trash."
        target = [] if action == "archive" else [self.destination(destination)]
        self.post(path + "/modify", {"addLabelIds": target, "removeLabelIds": ["INBOX"]})
        return "Archived in Gmail." if not target else "Labeled and archived in Gmail."

    def mime(self, message_id):
        data = self.download(f"/users/me/messages/{segment(message_id)}",
                             MAX_ARCHIVE_BYTES * 4 // 3 + 4096, params={"format": "raw"})
        return decode_bytes(json.loads(data)["raw"])


class GoogleCalendar(Mailbox):
    endpoint = "https://www.googleapis.com"
    version_path = "/calendar/v3"

    def events(self, start, end):
        params = {
            "timeMin": start.isoformat(), "timeMax": end.isoformat(), "singleEvents": "true",
            "showDeleted": "false", "orderBy": "startTime",
            "fields": "nextPageToken,items(id,summary,start,end,status,location,htmlLink)",
        }
        while True:
            page = self.get("/calendars/primary/events", params)
            for event in page.get("items", []):
                if event.get("status") != "cancelled":
                    start_data, end_data = event["start"], event["end"]
                    yield {
                        "id": event["id"], "title": event.get("summary") or "(Untitled appointment)",
                        "start": start_data.get("dateTime") or start_data["date"],
                        "end": end_data.get("dateTime") or end_data["date"],
                        "all_day": "date" in start_data, "location": event.get("location", ""),
                        "url": event.get("htmlLink", ""),
                    }
            if not page.get("nextPageToken"):
                return
            params["pageToken"] = page["nextPageToken"]


def make_provider(provider, access_token, transport=None):
    return {"outlook": Outlook, "gmail": Gmail}[provider](access_token, transport)
