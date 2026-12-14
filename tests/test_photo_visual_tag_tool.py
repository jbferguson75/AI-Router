from pathlib import Path

from streamlit.testing.v1 import AppTest

from agent_store import AgentStore, PHOTO_VISUAL_TAG_PREFIX
from agent_worker import process_next
from photo_agent import embed_keywords
from photo_visual_tag_tool import VisualTagTool
from test_photo_agents import image_bytes, keywords


def write_photo(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(embed_keywords(image_bytes(b"Maya", taken="2026:01:02 12:00:00"), ["Maya", "Colorado"]))
    return path


def test_tools_tags_subfolders_reports_progress_and_skips_a_completed_photo_by_model(tmp_path, monkeypatch):
    store = AgentStore(tmp_path / "agents.sqlite3")
    root = tmp_path / "photos"
    nested = write_photo(root / "nested" / "garden.jpg")
    calls = []

    def suggest(data, model):
        with store.connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE item = ? AND status = 'running'",
                             (PHOTO_VISUAL_TAG_PREFIX + str(nested),)).fetchone()
        progress = store.decode_job(row)["result"]["progress"]
        assert progress["current"] == nested.name
        assert progress["stage"] == "Generating visual tags"
        calls.append(model)
        return ["garden", "sunshine"]

    monkeypatch.setattr("photo_visual_tag_tool.suggest_visual_tags", suggest)
    app = AppTest.from_string(
        "from agent_store import AgentStore\nfrom photo_visual_tag_tool_ui import render_visual_tag_tool\n"
        f"render_visual_tag_tool(AgentStore({str(store.path)!r}))",
    ).run(timeout=15)
    app.text_input(key="visual_tag_folder").set_value(str(root))
    app.text_input(key="visual_tag_model").set_value("local-vision")
    app.button(key="visual_tag_start").click().run()
    assert not app.exception and not app.error
    assert keywords(nested) == ["Maya", "Colorado"]
    assert any("Visual tagging queued" in caption.value for caption in app.caption)
    while process_next(store, {}, []):
        pass
    app.run()
    assert not app.exception
    assert keywords(nested) == ["Maya", "Colorado", "garden", "sunshine"]
    assert calls == ["local-vision"]
    assert app.get("progress")

    tool = VisualTagTool(store)
    assert tool.queue(str(root), "local-vision")
    while process_next(store, {}, []):
        pass
    assert calls == ["local-vision"]
    assert tool.queue(str(root), "local-vision", recheck=True)
    while process_next(store, {}, []):
        pass
    assert calls == ["local-vision", "local-vision"]
    assert keywords(nested) == ["Maya", "Colorado", "garden", "sunshine"]


def test_visual_tagging_keeps_hardlinks_to_organized_photos(tmp_path, monkeypatch):
    store = AgentStore(tmp_path / "agents.sqlite3")
    tool = VisualTagTool(store)
    archive = tmp_path / "archive"
    photo = write_photo(archive / "2026" / "Locations" / "Denver" / "garden.jpg")
    people = archive / "2026" / "People" / "Maya" / photo.name
    people.parent.mkdir(parents=True)
    people.hardlink_to(photo)
    monkeypatch.setattr("photo_visual_tag_tool.suggest_visual_tags", lambda *_: ["garden"])
    assert tool.queue(str(archive), "vision")
    while process_next(store, {}, []):
        pass
    assert tool.latest()["result"]["total"] == 1
    assert people.samefile(photo)
    assert keywords(Path(people)) == ["Maya", "Colorado", "garden"]
