import os
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from agent_store import AgentStore
from agent_worker import process_next
from photo_agent import PhotoGallery, embed_keywords
from photo_person_rename import PersonRename
from photo_shortcuts import shortcut_target, write_shortcuts
from test_photo_agents import FakeFaces, gps_tags, image_bytes, keywords


def photo(path, tags):
    path.parent.mkdir(parents=True, exist_ok=True)
    gps = gps_tags((39, 44, 21), "N", (104, 59, 6), "W")
    path.write_bytes(embed_keywords(image_bytes(b"Maya", gps=gps, taken="2003:01:02 03:04:05"), tags))
    return path


@pytest.mark.skipif(os.name != "nt", reason="Requires native Windows shortcuts")
def test_gui_renames_tags_and_people_entries_in_one_year(tmp_path):
    db_path = tmp_path / "agents.sqlite3"
    store = AgentStore(db_path)
    gallery = PhotoGallery(store)
    gallery.enroll("Mayaa", b"Maya", FakeFaces())
    library = tmp_path / "library"
    year = library / "2020"
    primary = photo(year / "Locations" / "Denver, Colorado" / "a.jpg", ["Mayaa", "Jordan", "Colorado"])
    outside = photo(library / "2021" / "Locations" / "Unknown" / "b.jpg", ["Mayaa"])
    outside_old = outside.read_bytes()
    local, online = write_shortcuts(primary, year / "People" / "Mayaa", "https://onedrive.live.com/?id=original")
    older_copy = photo(year / "People" / "Mayaa" / "older-copy.jpg", ["Mayaa"])
    other = year / "People" / "Jordan" / primary.name
    other.parent.mkdir()
    other.hardlink_to(primary)
    app = AppTest.from_string(
        "from agent_store import AgentStore\nfrom photo_person_rename_ui import render_person_rename\n"
        f"render_person_rename(AgentStore({str(db_path)!r}))",
    ).run(timeout=15)
    app.text_input(key="person_rename_folder").set_value(str(year))
    app.text_input(key="person_rename_old").set_value("Mayaa")
    app.text_input(key="person_rename_new").set_value("Maya")
    app.button(key="person_rename_start").click().run()
    assert not app.exception and not app.error
    assert gallery.reference_snapshot()[1] == [("Maya", [1, 0])]
    assert gallery.apply_person_names({"tags": ["Mayaa"]}) == {"tags": ["Maya"], "person_aliases": []}
    while process_next(store, {}, []):
        pass
    _, counts, failures = PersonRename(store).status()
    assert counts == {"done": 2} and not failures
    app.run()
    assert any("2 retagged" in value.value for value in app.caption)
    assert keywords(primary) == ["Maya", "Jordan", "Colorado"]
    assert other.samefile(primary)
    for link in (local, online):
        assert not link.exists()
        assert shortcut_target(year / "People" / "Maya" / link.name) == primary
    assert keywords(year / "People" / "Maya" / older_copy.name) == ["Maya"]
    assert outside.read_bytes() == outside_old


def test_rename_requires_explicit_merge_for_two_gallery_identities(tmp_path):
    store = AgentStore(tmp_path / "agents.sqlite3")
    tool = PersonRename(store)
    tool.gallery.enroll("Mayaa", b"Maya", FakeFaces())
    tool.gallery.enroll("Maya", b"Jordan", FakeFaces())
    with pytest.raises(ValueError, match="already belongs"):
        tool.queue(str(tmp_path), "Mayaa", "Maya")
    assert tool.gallery.people() == {"Maya": 1, "Mayaa": 1}
    assert tool.queue(str(tmp_path), "Mayaa", "Maya", merge=True)
    assert tool.gallery.people() == {"Maya": 2}
    assert tool.gallery.apply_person_names({"tags": ["Mayaa"]}) == {"tags": ["Maya"], "person_aliases": []}


def test_case_only_rename_updates_actual_folder_and_tag_spelling(tmp_path):
    store = AgentStore(tmp_path / "agents.sqlite3")
    tool = PersonRename(store)
    year = tmp_path / "2020"
    primary = photo(year / "Locations" / "Unknown" / "a.jpg", ["maya"])
    people = year / "People"
    (people / "maya").mkdir(parents=True)
    assert tool.queue(str(year), "maya", "Maya")
    while process_next(store, {}, []):
        pass
    run, counts, failures = tool.status()
    assert [child.name for child in people.iterdir()] == ["Maya"]
    assert keywords(primary) == ["Maya"]
    assert run["result"]["issues"] == 0
    assert counts == {"done": 1} and not failures
