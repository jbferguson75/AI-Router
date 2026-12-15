from pathlib import Path
import time
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from agent_store import AgentStore
from agent_worker import process_next, scan_agents
from photo_agent import PHOTO_KIND, PhotoOrganizer, photo_settings, version
from photo_history_import import PhotoHistoryImport


def create(path, data=b"fixture"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def organizer(store, name, source, archive):
    return store.create_agent(PHOTO_KIND, name, photo_settings(str(source), str(archive)))


def complete(store, agent_id, source, destination):
    store.enqueue(agent_id, [(str(source), version(source.stat()))])
    job = store.claim([agent_id])
    assert store.transition(job["id"], "running", "done", {"sha256": "processed", "outputs": [str(destination)]})


def scan(store, agent_id):
    with patch("photo_agent.time.time", return_value=time.time() + 10):
        return list(PhotoOrganizer(store).scan(store.get_agent(agent_id)))


def test_deleted_agent_history_is_reused_by_new_parent_agent_until_reset(tmp_path, monkeypatch):
    store = AgentStore(tmp_path / "agents.sqlite3")
    originals = tmp_path / "originals"
    archive = tmp_path / "archive"
    source = create(originals / "2026" / "photo.jpg")
    archived = create(archive / "2026" / "Locations" / "Unknown" / source.name)
    yearly = organizer(store, "Yearly", source.parent, archive)
    complete(store, yearly, source, archived)
    assert store.delete_agent(yearly)
    parent = organizer(store, "Parent", originals, archive)
    another_archive = organizer(store, "Separate archive", originals, tmp_path / "separate")
    assert not scan(store, parent)
    assert len(scan(store, another_archive)) == 1

    # A job queued before the shared history became available must also skip the source bytes.
    store.enqueue(parent, [(str(source), version(source.stat()))])
    def unexpected_read(*args):
        raise AssertionError("The processed source was opened.")
    monkeypatch.setattr("photo_agent.read_source", unexpected_read)
    assert process_next(store, {PHOTO_KIND: PhotoOrganizer(store)}, [parent])
    assert store.counts(parent) == {"skipped": 1}
    store.reset_jobs(parent)
    assert len(scan(store, parent)) == 1
    assert archived.exists()


def test_old_completed_jobs_are_migrated_and_reused_after_deletion(tmp_path):
    db_path = tmp_path / "agents.sqlite3"
    store = AgentStore(db_path)
    source = create(tmp_path / "originals" / "2026" / "photo.jpg")
    archive = tmp_path / "archive"
    output = create(archive / "2026" / "Locations" / "Unknown" / source.name)
    old = organizer(store, "Old agent", source.parent, archive)
    complete(store, old, source, output)
    with store.connect() as db:
        db.execute("DROP TABLE processed_photo_files")
    upgraded = AgentStore(db_path)
    assert upgraded.delete_agent(old)
    parent = organizer(upgraded, "Parent", source.parent.parent, archive)
    assert not scan(upgraded, parent)


def test_worker_clears_recorded_queue_in_bulk_without_touching_pending_recycling(tmp_path):
    store = AgentStore(tmp_path / "agents.sqlite3")
    originals = tmp_path / "originals"
    archive = tmp_path / "archive"
    sources = [create(originals / f"photo{i}.jpg") for i in range(3)]
    items = [(str(path), version(path.stat())) for path in sources]
    original_agent = organizer(store, "Original", originals, archive)
    paused_agent = organizer(store, "Paused", originals, archive)
    other_archive = organizer(store, "Separate archive", originals, tmp_path / "separate")
    for agent in (paused_agent, other_archive):
        store.enqueue(agent, items)
    for path in sources[:2]:
        complete(store, original_agent, path, archive / path.name)
    store.enqueue(original_agent, items[2:])
    recycle = store.claim([original_agent])
    store.transition(recycle["id"], "running", "queued", {
        "recycle_pending": True, "sha256": "processed", "outputs": [str(archive / sources[2].name)],
    })
    # A newer version of a recorded filename still needs processing.
    store.enqueue(paused_agent, [(str(sources[0]), "10:20:30")])
    for agent in (original_agent, paused_agent, other_archive):
        store.set_enabled(agent, False)

    with patch.object(Path, "stat", side_effect=AssertionError("Batch cleanup must only use SQLite")):
        assert scan_agents(store, {PHOTO_KIND: PhotoOrganizer(store)}) == []

    assert store.counts(paused_agent) == {"queued": 1}
    assert store.jobs(paused_agent, ("queued",))[0]["version"] == "10:20:30"
    assert store.counts(original_agent) == {"done": 2, "queued": 1}
    assert store.counts(other_archive) == {"queued": 3}
    assert store.recorded_photo_count(store.get_agent(paused_agent)) == 3
    assert store.recorded_photo_count(store.get_agent(original_agent)) == 1


def test_gui_restores_unique_names_without_opening_media(tmp_path, monkeypatch):
    store = AgentStore(tmp_path / "agents.sqlite3")
    originals = tmp_path / "originals"
    archive = tmp_path / "archive"
    photo = create(originals / "2026" / "portrait.HEIC")
    legacy = create(originals / "2026" / "scan.jpg")
    ambiguous_1 = create(originals / "2026" / "IMG_1000.jpg")
    ambiguous_2 = create(originals / "2025" / ambiguous_1.name)
    modified = create(originals / "2026" / "changed.jpg")
    destination = archive / "2026" / "Locations" / "Unknown"
    create(destination / "portrait.jpg", b"converted")
    create(destination / f"scan--{'a' * 32}.jpg")
    create(destination / ambiguous_1.name)
    create(destination / modified.name)
    original_open = Path.open

    def metadata_only(path, *args, **kwargs):
        if path.is_relative_to(originals) or path.is_relative_to(archive):
            raise AssertionError(f"File contents were opened: {path.name}")
        return original_open(path, *args, **kwargs)

    app = AppTest.from_string(
        "from agent_store import AgentStore\nfrom photo_history_import_ui import render_photo_history_import\n"
        f"render_photo_history_import(AgentStore({str(store.path)!r}))",
    ).run(timeout=15)
    app.text_input(key="photo_history_source").set_value(str(originals))
    app.text_input(key="photo_history_archive").set_value(str(archive))
    app.button(key="photo_history_preview").click().run()
    tool = PhotoHistoryImport(store)
    queued = tool.latest()
    with monkeypatch.context() as guard:
        guard.setattr(Path, "open", metadata_only)
        assert process_next(store, {}, [])
    preview = tool.latest()["result"]
    assert (preview["matched"], preview["ambiguous"]) == (3, 2)
    assert not store.photo_history(archive, originals)
    latest = PhotoHistoryImport.latest
    stale = [queued]

    def latest_during_completion(instance):
        return stale.pop() if stale else latest(instance)

    with monkeypatch.context() as race:
        race.setattr(PhotoHistoryImport, "latest", latest_during_completion)
        app.run()
    assert not app.exception and not app.error
    assert "portrait.HEIC" in app.dataframe[0].value.to_string()
    parent = organizer(store, "Parent", originals, archive)
    store.enqueue(parent, [(str(path), version(path.stat())) for path in (photo, legacy, ambiguous_1)])
    create(modified, b"this photo changed after preview")
    app.button(key="photo_history_apply").click().run()
    with monkeypatch.context() as guard:
        guard.setattr(Path, "open", metadata_only)
        assert process_next(store, {}, [])
    assert tool.latest()["result"]["imported"] == 2
    assert tool.latest()["result"]["changed"] == 1
    pending, = store.jobs(parent, ("queued",))
    assert Path(pending["item"]) == ambiguous_1
    assert {Path(path) for path, _ in scan(store, parent)} == {ambiguous_1, ambiguous_2, modified}
    assert not store.has_processed_photo(archive, photo, version=f"{photo.stat().st_size}:1:0")
    assert store.has_processed_photo(archive, legacy, version=version(legacy.stat()))
