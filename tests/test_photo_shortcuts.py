from pathlib import Path
import os

import httpx
import pytest

from agent_store import AgentStore
from agent_worker import process_next
from onedrive_access import OneDriveSession, quickxor
from photo_agent import embed_keywords
from photo_deletion import recycle_links
from photo_people import convert_people_links
from photo_shortcuts import cloud_shortcut, relative_target, shortcut_paths, shortcut_relative, shortcut_target, write_shortcuts
from rebuild_people_shortcuts import latest_rebuild, queue_rebuild, rebuild
from test_photo_agents import image_bytes


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows Shell creates the local shortcuts")


def test_conversion_replaces_verified_links_and_keeps_photos_waiting_for_onedrive(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    year = root / "2026"
    location = year / "Locations" / "Denver, Colorado"
    location.mkdir(parents=True)
    people = year / "People" / "Maya"
    people.mkdir(parents=True)
    synced, pending = location / "synced.jpg", location / "pending.jpg"
    synced.write_bytes(b"photo already synced")
    pending.write_bytes(b"photo still syncing")
    synced_link, pending_link = people / synced.name, people / pending.name
    synced_link.hardlink_to(synced)
    pending_link.hardlink_to(pending)
    url = "https://onedrive.live.com/?id=sample"
    monkeypatch.setattr("photo_people.web_photo_url", lambda path: url if path == synced else None)

    assert convert_people_links(root, {".jpg"}) == (1, 1, 0)
    assert not synced_link.exists()
    assert pending_link.samefile(pending)
    assert synced.read_bytes() == b"photo already synced"
    local, online = shortcut_paths(synced, people)
    assert shortcut_target(local) == shortcut_target(online) == synced
    assert f"URL={url}\n" in online.read_text(encoding="utf-8")
    assert {Path(link["path"]) for link in recycle_links(synced, [0, 0])} == {local, online}


def test_windows_shell_resolves_the_relative_shortcut_after_a_move(tmp_path):
    import pythoncom
    from win32com.shell import shell

    root = tmp_path.resolve()
    year = root / "2026"
    copy = year / "Locations" / "Denver, Colorado" / "photo.jpg"
    copy.parent.mkdir(parents=True)
    copy.write_bytes(b"photo")
    paths = write_shortcuts(copy, year / "People" / "Maya", "https://onedrive.live.com/?id=sample")
    moved = year.rename(root / "2027")
    expected = moved / "Locations" / "Denver, Colorado" / copy.name
    local, online = (moved / "People" / "Maya" / path.name for path in paths)
    assert shortcut_target(local) == shortcut_target(online) == expected
    pythoncom.CoInitialize()
    try:
        link = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink)
        link.QueryInterface(pythoncom.IID_IPersistFile).Load(str(local))
        link.Resolve(0, 1 | 16 | 32)  # No UI, target search or distributed tracking.
        assert Path(link.GetPath(0)[0]) == expected
    finally:
        pythoncom.CoUninitialize()


def test_rebuild_uses_synced_urls_and_photo_tags_without_overwriting_other_shortcuts(tmp_path):
    root = tmp_path.resolve() / "Archive on another PC"
    year = root / "2026"
    denver = year / "Locations" / "Denver, Colorado"
    boulder = year / "Locations" / "Boulder, Colorado"
    maya, denver_person = year / "People" / "Maya", year / "People" / "Denver"
    for folder in (denver, boulder, maya, denver_person):
        folder.mkdir(parents=True)
    named_by_url = denver / "IMG.JPG"
    named_by_tag = boulder / "IMG.JPG"
    no_person = denver / "scenery.jpg"
    named_by_url.write_bytes(image_bytes(b"only a URL proves this match"))
    named_by_tag.write_bytes(embed_keywords(image_bytes(b"match by name"), ["Maya"]))
    no_person.write_bytes(embed_keywords(image_bytes(b"place label, not a person"), ["Denver", "Colorado"]))
    local, synced = shortcut_paths(named_by_url, maya)
    cloud = cloud_shortcut(named_by_url, maya, "https://onedrive.live.com/?id=sample")
    synced.write_bytes(cloud)
    local.write_bytes(b"An unrelated shortcut already uses the default name")
    original = {path: path.read_bytes() for path in (named_by_url, named_by_tag, no_person, local, synced)}

    store = AgentStore(tmp_path / "agents.sqlite3")
    assert queue_rebuild(store, str(root))
    assert not queue_rebuild(store, str(root))
    assert process_next(store, {}, [])
    job = latest_rebuild(store)
    assert job["status"] == "done"
    summary = job["result"]
    assert summary["matched"] == summary["created"] == 2 and summary["issues"] == 0
    actual = {shortcut_target(path): path for path in maya.glob("*.lnk") if path != local}
    assert set(actual) == {named_by_url, named_by_tag}
    for photo, shortcut in actual.items():
        assert shortcut_relative(shortcut) == relative_target(photo, maya)
    assert not list(denver_person.iterdir())
    assert all(path.read_bytes() == data for path, data in original.items())
    assert rebuild(year)["created"] == 0

    moved = root.rename(tmp_path / "Moved archive")
    for photo, shortcut in actual.items():
        assert shortcut_target(moved / shortcut.relative_to(root)) == moved / photo.relative_to(root)


def test_graph_url_requires_the_matching_cloud_file(tmp_path, monkeypatch):
    photo = tmp_path / "photo #1.jpg"
    photo.write_bytes(b"abc")
    expected = "YRDDGAAAAAAAAAAAAwAAAAAAAAA="
    assert quickxor(photo) == expected
    session = OneDriveSession(tmp_path / "credentials.json")
    monkeypatch.setattr(session, "token", lambda: "test-access-token")
    item = {"name": photo.name, "size": 3, "file": {"hashes": {"quickXorHash": expected}},
            "webUrl": "https://onedrive.live.com/?id=sample"}

    def lookup(url, **kwargs):
        assert url.endswith("/photo%20%231.jpg")
        assert kwargs["headers"] == {"Authorization": "Bearer test-access-token"}
        return httpx.Response(200, json=item)

    monkeypatch.setattr("onedrive_access.httpx.get", lookup)
    assert session.photo_url(tmp_path, photo) == item["webUrl"]
    photo.write_bytes(b"abd")
    assert session.photo_url(tmp_path, photo) is None
