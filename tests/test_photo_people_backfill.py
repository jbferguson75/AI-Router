from datetime import date, datetime
import os
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from agent_store import AgentStore
from agent_worker import process_next
from media_dates import photo_capture_date
from photo_agent import embed_keywords
from photo_people_backfill import PeopleBackfill, READY, REVIEW
from photo_shortcuts import cloud_shortcut, shortcut_paths, shortcut_target, write_shortcuts
from test_photo_agents import FakeFaces, image_bytes, keywords


def setup_backfill(tmp_path):
    store = AgentStore(tmp_path / "agents.sqlite3")
    tool = PeopleBackfill(store)
    tool.gallery.enroll("Anna Ferguson", b"Maya", FakeFaces())
    tool.gallery.set_name_from_date("anna ferguson", "Anna Goff", date(2026, 6, 20))
    return store, tool


def photo(year, filename, tags, taken=None):
    path = year / "Locations" / "Denver, Colorado" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(embed_keywords(image_bytes(filename.encode(), taken=taken), tags))
    return path


def online_shortcut(path, person, url="https://onedrive.live.com/?id=photo"):
    folder = path.parents[2] / "People" / person
    folder.mkdir(parents=True, exist_ok=True)
    _, shortcut = shortcut_paths(path, folder)
    shortcut.write_bytes(cloud_shortcut(path, folder, url))
    return shortcut


def test_gui_previews_backfill_and_requires_manual_date_review(tmp_path):
    store, tool = setup_backfill(tmp_path)
    year = tmp_path / "archive" / "2026"
    earlier = photo(year, "earlier.jpg", ["Anna Goff", "garden"], "2026:06:19 12:00:00")
    later = photo(year, "later.jpg", ["Anna Ferguson"], "2026:06:20 12:00:00")
    undated = photo(year, "manual.jpg", ["Anna Goff"])
    modified = datetime(2026, 6, 21, 12).timestamp()
    os.utime(undated, (modified, modified))
    skip = photo(year, "skip.jpg", ["Anna Goff"])
    unrelated = photo(year, "other.jpg", ["Jordan"])
    correct = photo(year, "correct.jpg", ["Anna Ferguson", "party"], "2026:06:16 12:00:00")
    earlier_link = online_shortcut(earlier, "Anna Goff")
    later_link = online_shortcut(later, "Anna Ferguson")
    undated_link = online_shortcut(undated, "Anna Goff")
    skipped_link = online_shortcut(skip, "Anna Goff")
    correct_link = online_shortcut(correct, "Anna Ferguson")
    original = {path: path.read_bytes() for path in (earlier, later, undated, skip, unrelated, correct)}
    app = AppTest.from_string(
        "from agent_store import AgentStore\nfrom photo_people_backfill_ui import render_people_backfill\n"
        f"render_people_backfill(AgentStore({str(store.path)!r}))",
    ).run(timeout=15)
    app.text_input(key="people_backfill_folder").set_value(str(year))
    app.button(key="people_backfill_preview").click().run()
    assert process_next(store, {}, [])
    scan = tool.latest()
    assert tool.counts(scan["id"]) == {READY: 2, REVIEW: 2}
    assert not process_next(store, {}, [])
    app.run()
    assert not app.exception
    assert app.button(key="people_backfill_apply").proto.disabled
    assert "Anna Ferguson" in app.dataframe[0].value.to_string()
    with pytest.raises(ValueError, match="missing capture date"):
        tool.approve(scan)
    assert all(path.read_bytes() == data for path, data in original.items())
    assert shortcut_target(earlier_link) == earlier

    assert app.date_input[0].value == date(2026, 6, 21)
    app.date_input[0].set_value(date(2026, 5, 3))
    next(button for button in app.button if button.label == "Use this date").click().run()
    next(button for button in app.button if button.label == "Skip this photo").click().run()
    assert not app.exception and not app.error
    assert not app.button(key="people_backfill_apply").proto.disabled
    assert keywords(undated) == ["Anna Goff"]
    app.button(key="people_backfill_apply").click().run()
    while process_next(store, {}, []):
        pass
    assert tool.counts(scan["id"]).get("done") == 3
    assert set(keywords(earlier)) == {"Anna Ferguson", "garden"}
    assert set(keywords(later)) == {"Anna Goff", "Anna Ferguson"}
    assert keywords(undated) == ["Anna Ferguson"] and photo_capture_date(undated.read_bytes()) is None
    assert skip.read_bytes() == original[skip] and unrelated.read_bytes() == original[unrelated]
    for photo_path, previous, corrected in (
        (earlier, earlier_link, "Anna Ferguson"), (later, later_link, "Anna Goff"),
        (undated, undated_link, "Anna Ferguson"),
    ):
        assert not previous.exists()
        assert shortcut_target(year / "People" / corrected / previous.name) == photo_path
    assert shortcut_target(skipped_link) == skip
    assert shortcut_target(correct_link) == correct and correct.read_bytes() == original[correct]
    assert tool.gallery.people() == {"Anna Goff": 1}


@pytest.mark.skipif(os.name != "nt", reason="Requires Windows Shell shortcuts")
def test_preserves_native_shortcut_and_other_people_hardlink(tmp_path):
    store, tool = setup_backfill(tmp_path)
    year = tmp_path / "2026"
    older = photo(year, "older.jpg", ["Anna Goff", "Jordan"], "2026:05:01 10:00:00")
    local, cloud = write_shortcuts(older, year / "People" / "Anna Goff", "https://onedrive.live.com/?id=older")
    jordan = year / "People" / "Jordan" / older.name
    jordan.parent.mkdir()
    jordan.hardlink_to(older)
    assert tool.queue(str(year), "anna ferguson") and process_next(store, {}, [])
    assert tool.approve(tool.latest()) == 1
    while process_next(store, {}, []):
        pass
    assert tool.counts(tool.latest()["id"]) == {"done": 1}
    assert jordan.samefile(older)
    for link in (local, cloud):
        assert not link.exists()
        assert shortcut_target(year / "People" / "Anna Ferguson" / link.name) == older
