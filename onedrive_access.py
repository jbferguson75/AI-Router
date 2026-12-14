"""Read OneDrive photo URLs without creating sharing links."""

import argparse
import base64
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import time
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx

from agent_store import AgentStore, DATA_DIR
from photo_faces import atomic_write


AUTHORITY = "https://login.microsoftonline.com/common/oauth2/v2.0"
SCOPE = "https://graph.microsoft.com/Files.Read offline_access"
GRAPH = "https://graph.microsoft.com/v1.0/me/drive"


def credential_path(root):
    key = hashlib.sha256(str(root).casefold().encode()).hexdigest()
    return DATA_DIR / "onedrive" / f"{key}.json"


def quickxor(path):
    import numpy as np

    # Bytes 160 positions apart rotate to the same bit offset. Fold those rows first.
    folded = np.zeros(160, dtype=np.uint8)
    length = 0
    with path.open("rb") as source:
        while chunk := source.read(160 * 8192):
            block = np.frombuffer(chunk, dtype=np.uint8)
            full = block.size - block.size % 160
            if full:
                folded ^= np.bitwise_xor.reduce(block[:full].reshape(-1, 160), axis=0)
            if full < block.size:
                folded[:block.size - full] ^= block[full:]
            length += block.size
    value = 0
    for index, byte in enumerate(folded):
        shift = index * 11 % 160
        value ^= (int(byte) << shift) | (int(byte) >> (160 - shift))
    value = (value & ((1 << 160) - 1)) ^ (length << 96)
    return base64.b64encode(value.to_bytes(20, "little")).decode("ascii")


def save_credentials(path, client_id, refresh_token):
    from win32crypt import CryptProtectData

    token = CryptProtectData(refresh_token.encode(), "AI Router OneDrive", None, None, None, 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, json.dumps({"client_id": client_id, "token": base64.b64encode(token).decode()}).encode())


def authorize(root, client_id):
    client_id = str(UUID(client_id))
    with httpx.Client(timeout=15, follow_redirects=False) as client:
        response = client.post(f"{AUTHORITY}/devicecode", data={"client_id": client_id, "scope": SCOPE})
        if not response.is_success:
            raise ValueError(f"Microsoft rejected OneDrive sign-in ({response.status_code}). Check the public app registration.")
        flow = response.json()
        print(flow["message"], flush=True)
        interval = max(5, flow.get("interval", 5))
        deadline = time.monotonic() + flow["expires_in"]
        while time.monotonic() + interval < deadline:
            time.sleep(interval)
            response = client.post(f"{AUTHORITY}/token", data={"client_id": client_id,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code", "device_code": flow["device_code"]})
            token = response.json()
            if response.is_success and token.get("refresh_token"):
                # Confirm the grant can read the signed-in account's files before storing it.
                drive = client.get(f"{GRAPH}/root", headers={"Authorization": f"Bearer {token['access_token']}"},
                                   params={"$select": "id"})
                if not drive.is_success:
                    raise ValueError("The signed-in account did not grant read-only OneDrive access.")
                save_credentials(credential_path(root), client_id, token["refresh_token"])
                return
            if token.get("error") == "slow_down":
                interval += 5
            elif token.get("error") != "authorization_pending":
                raise ValueError("OneDrive sign-in was declined or the app cannot use device sign-in.")
    raise ValueError("OneDrive sign-in timed out.")


@lru_cache(maxsize=8)
def session_for(path):
    return OneDriveSession(path)


class OneDriveSession:
    def __init__(self, path):
        self.path = path
        self.stamp = None
        self.expires = 0
        self.access_token = ""

    def token(self):
        from win32crypt import CryptUnprotectData

        stamp = self.path.stat().st_mtime_ns
        if stamp != self.stamp or time.monotonic() >= self.expires:
            credentials = json.loads(self.path.read_text(encoding="utf-8"))
            _, token = CryptUnprotectData(base64.b64decode(credentials["token"]), None, None, None, 0)
            response = httpx.post(f"{AUTHORITY}/token", timeout=15, data={
                "client_id": credentials["client_id"], "grant_type": "refresh_token",
                "refresh_token": token.decode(), "scope": SCOPE,
            })
            if not response.is_success:
                raise ValueError(f"OneDrive authorization failed ({response.status_code}). Reconnect the account.")
            data = response.json()
            self.access_token = data["access_token"]
            self.expires = time.monotonic() + max(0, data["expires_in"] - 90)
            if data.get("refresh_token"):
                save_credentials(self.path, credentials["client_id"], data["refresh_token"])
            self.stamp = self.path.stat().st_mtime_ns
        return self.access_token

    def photo_url(self, root, path):
        remote = "/".join(quote(part, safe="") for part in path.relative_to(root).parts)
        try:
            response = httpx.get(f"{GRAPH}/root:/{remote}", params={"$select": "name,size,file,webUrl"},
                                 headers={"Authorization": f"Bearer {self.token()}"}, timeout=15, follow_redirects=False)
        except httpx.HTTPError as error:
            raise OSError("OneDrive web-link lookup failed. Check the connection and retry.") from error
        if response.status_code == 404:
            return None
        if not response.is_success:
            error = OSError(f"OneDrive web-link lookup returned HTTP {response.status_code}.")
            retry_after = response.headers.get("retry-after", "")
            if retry_after.isdecimal():
                error.retry_after = int(retry_after)
            raise error
        item = response.json()
        if (item.get("file") is None or item.get("name", "").casefold() != path.name.casefold()
                or item.get("size") != path.stat().st_size):
            return None
        hashes = item["file"].get("hashes", {})
        if expected := hashes.get("sha1Hash"):
            with path.open("rb") as source:
                matches = hashlib.file_digest(source, "sha1").hexdigest().casefold() == expected.casefold()
        else:
            expected = hashes.get("quickXorHash")
            matches = bool(expected and quickxor(path) == expected)
        return item.get("webUrl") if matches else None


def main():
    parser = argparse.ArgumentParser(description="Connect OneDrive and convert the photo organizer's People entries to shortcuts.")
    parser.add_argument("--root", type=Path, required=True, help="The local OneDrive sync root for the account you connect.")
    parser.add_argument("--connect", metavar="CLIENT_ID", help="Microsoft app client ID for read-only OneDrive device sign-in.")
    args = parser.parse_args()
    root = args.root.expanduser().resolve()
    from photo_shortcuts import onedrive_root

    if onedrive_root(root) != root:
        parser.error("Choose the root of a OneDrive account synced on this Windows PC.")
    store = AgentStore()
    agents = [agent for agent in store.agents() if agent["kind"] == "photo"
              and Path(agent["settings"]["output"]).is_relative_to(root)]
    if not agents:
        parser.error("No photo organizers write under that OneDrive root.")
    try:
        if args.connect:
            authorize(root, args.connect)
        elif not credential_path(root).is_file():
            parser.error("Connect this OneDrive account with --connect before converting the library.")
        for agent in agents:
            store.queue_photo_shortcuts(agent["id"], uuid4().hex, {})
    except (OSError, ValueError, httpx.HTTPError) as error:
        parser.exit(1, f"{error}\n")
    print(f"Queued shortcut conversion for {len(agents)} photo organizers. Check their Activity tabs for results.")


if __name__ == "__main__":
    main()
