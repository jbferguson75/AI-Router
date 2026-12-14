"""Local browser OAuth flow for personal Outlook and Gmail accounts."""

import argparse
import base64
from getpass import GetPassWarning, getpass
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlsplit
import webbrowser
import warnings

import httpx

from agent_store import AgentStore
from mail_state import MAIL_KIND, MailState


MICROSOFT = "https://login.microsoftonline.com/consumers/oauth2/v2.0"
OAUTH = {
    "outlook": (f"{MICROSOFT}/authorize", f"{MICROSOFT}/token",
                "offline_access https://graph.microsoft.com/User.Read https://graph.microsoft.com/Mail.ReadWrite"),
    "gmail": ("https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token",
              "https://www.googleapis.com/auth/gmail.modify"),
}
CALENDAR_SCOPES = {
    "outlook": "https://graph.microsoft.com/Calendars.ReadBasic",
    "gmail": "https://www.googleapis.com/auth/calendar.events.owned.readonly",
}


def requested_scopes(provider, include_calendar=False):
    base = OAUTH[provider][2]
    return f"{base} {CALENDAR_SCOPES[provider]}" if include_calendar else base


def calendar_granted(provider, token):
    scopes = token.get("scope")
    if scopes is None:
        return True  # OAuth permits omission when the granted scopes match the request.
    requested = CALENDAR_SCOPES[provider].casefold()
    granted = {scope.casefold() for scope in scopes.split()}
    return requested in granted or (
        provider == "outlook" and requested.rsplit("/", 1)[-1] in granted
    )


def exchange_token(provider, credentials, grant):
    data = grant | {"client_id": credentials["client_id"]}
    if credentials.get("client_secret"):
        data["client_secret"] = credentials["client_secret"]
    response = httpx.post(OAUTH[provider][1], data=data, timeout=20, follow_redirects=False)
    if response.status_code != 200:
        raise ValueError(f"Mailbox authorization failed (HTTP {response.status_code}). Reconnect the account.")
    result = response.json()
    if not result.get("access_token"):
        raise ValueError("The provider did not return an access token.")
    return result


def authorize(provider, credentials, include_calendar=False):
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
    received = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, _format, *args):
            pass  # Callback query strings can contain authorization codes.

        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            code = query.get("code", [""])[0]
            error = query.get("error", [""])[0]
            valid = url.path == "/" and secrets.compare_digest(query.get("state", [""])[0], state)
            self.send_response(200 if valid else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if valid:
                received.update(code=code, error=error)
                self.wfile.write(b"Authorization received. Return to the AI Router terminal.")
            else:
                self.wfile.write(b"Invalid authorization callback.")

    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        host = "localhost" if provider == "outlook" else "127.0.0.1"
        redirect = f"http://{host}:{server.server_port}"
        authorize_url = OAUTH[provider][0]
        params = {
            "client_id": credentials["client_id"], "redirect_uri": redirect,
            "response_type": "code", "scope": requested_scopes(provider, include_calendar), "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256",
        }
        if provider == "gmail":
            params.update(access_type="offline", prompt="consent")
        else:
            params.update(prompt="select_account")
        url = authorize_url + "?" + urlencode(params)
        print("Complete consent in your local browser. If it does not open, use this URL:")
        print(url, flush=True)
        webbrowser.open(url)
        deadline = time.monotonic() + 300
        server.timeout = 1
        while not received and time.monotonic() < deadline:
            server.handle_request()
    if not received.get("code") or received.get("error"):
        raise ValueError("Mailbox consent was declined or timed out.")
    return exchange_token(provider, credentials, {
        "grant_type": "authorization_code", "code": received["code"],
        "redirect_uri": redirect, "code_verifier": verifier,
    })


def main():
    parser = argparse.ArgumentParser(description="Connect a mailbox to a local AI Router agent.")
    parser.add_argument("agent_id")
    settings = parser.add_mutually_exclusive_group(required=True)
    settings.add_argument("--outlook-client-id")
    settings.add_argument("--gmail-client-json", type=Path)
    settings.add_argument("--imap-host")
    parser.add_argument("--imap-user")
    parser.add_argument("--imap-port", type=int, default=993)
    parser.add_argument("--include-calendar", action="store_true",
                        help="Also grant read-only calendar access for the daily planner.")
    args = parser.parse_args()
    store = AgentStore()
    agent = next((entry for entry in store.agents() if entry["id"] == args.agent_id
                  and entry["kind"] == MAIL_KIND), None)
    if not agent:
        parser.error("Create an email organizer in AI Router and use its connection ID.")
    provider = agent["settings"]["provider"]
    try:
        if args.include_calendar and provider not in CALENDAR_SCOPES:
            raise ValueError("Calendars can be connected through Outlook.com or Gmail.")
        if provider == "imap" and args.imap_host:
            from mail_imap import ImapMailbox, connection_settings

            if not args.imap_user:
                raise ValueError("Enter the IMAP username with --imap-user.")
            with warnings.catch_warnings():
                warnings.simplefilter("error", GetPassWarning)
                password = getpass("IMAP app password: ")
            credentials = connection_settings(args.imap_host, args.imap_port, args.imap_user, password)
            with ImapMailbox(credentials, 0) as mailbox:
                identity, address = mailbox.identity()
        elif provider == "outlook" and args.outlook_client_id:
            credentials = {"client_id": args.outlook_client_id.strip()}
        elif provider == "gmail" and args.gmail_client_json:
            installed = json.loads(args.gmail_client_json.read_text(encoding="utf-8"))["installed"]
            credentials = {"client_id": installed["client_id"], "client_secret": installed["client_secret"]}
        else:
            raise ValueError("Use the sign-in option for this agent's provider.")
        if provider != "imap":
            token = authorize(provider, credentials, args.include_calendar)
            if not token.get("refresh_token"):
                raise ValueError("The provider did not grant offline access.")
            from mail_providers import make_provider

            with make_provider(provider, token["access_token"]) as mailbox:
                identity, address = mailbox.identity()
            credentials = credentials | {
                "refresh_token": token["refresh_token"],
                "calendar_access": args.include_calendar and calendar_granted(provider, token),
            }
        MailState(store).bind(
            agent["id"], identity, address, credentials, agent["settings"]["backfill_days"],
        )
    except GetPassWarning:
        parser.exit(1, "Run the connection command in an interactive terminal to enter the app password.\n")
    except (OSError, ValueError, KeyError, httpx.HTTPError) as error:
        parser.exit(1, f"{error}\n")
    print(f"Connected {address}. Refresh AI Router to view the mailbox connection.")
    if args.include_calendar:
        print("Read-only calendar access granted." if credentials["calendar_access"]
              else "Calendar permission was not granted. Reconnect to include appointments.")


if __name__ == "__main__":
    main()
