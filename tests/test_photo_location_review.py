import json
import os
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from agent_store import AgentStore
from agent_worker import process_next
from photo_agent import PHOTO_KIND, embed_keywords, photo_settings
from photo_location_review import PhotoLocationReview, pending_location
from photo_locations import photo_coordinates
from photo_shortcuts import cloud_shortcut, shortcut_paths, shortcut_target, write_shortcuts
from test_photo_agents import gps_tags, image_bytes, keywords


def write_photo(path, gps=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(image_bytes(path.stem.encode(), gps=gps))
    return path


def test_renaming_a_custom_place_updates_its_existing_anchor_and_pending_photos(tmp_path, monkeypatch):
    monkeypatch.setattr("photo_location_review.nearest_city", lambda *_: "Denver, Colorado")
    store = AgentStore(tmp_path / "agents.sqlite3")
    review = PhotoLocationReview(store)
    root = tmp_path / "library"
    coordinate = [39.0, -104.0]
    gps = gps_tags((39, 0, 1), "N", (104, 0, 0), "W")
    custom = write_photo(root / "2020" / "Locations" / "Original park" / "a.jpg", gps)
    nearby = write_photo(root / "2021" / "Locations" / "Original park" / "b.jpg", gps)
    write_photo(root / "2022" / "Locations" / "Denver, Colorado" / "standard.jpg", gps)
    write_photo(tmp_path / "elsewhere" / "outside.jpg")
    agent = store.create_agent(PHOTO_KIND, "Photos", photo_settings(str(root), str(tmp_path / "output")))
    store.enqueue(agent, [("waiting.jpg", "1")])
    waiting = store.claim([agent])
    store.transition(waiting["id"], "running", "review",
                     {"gps_coordinates": coordinate, "gps_city": "Original park", "faces": []})
    with store.connect() as db:
        db.execute("INSERT INTO shared_photo_places VALUES (?, ?, ?)", (*coordinate, "Original park"))

    assert review.queue_folder(str(root)) == str(root)
    assert process_next(store, {}, [])
    assert not process_next(store, {}, [])
    scan = review.latest_scans()[str(root)]
    jobs, places = review.pending(scan["id"])
    first, second = jobs
    assert Path(first["result"]["path"]) == custom
    assert Path(second["result"]["path"]) == nearby
    old = pending_location(first["result"], places)
    assert old == ("Original park", coordinate)
    assert review.decide(first, old, "Corrected park, Colorado", modified=True)
    assert not review.decide(second, old, "Stale correction", modified=True)
    jobs, places = review.pending(scan["id"])
    assert [job["id"] for job in jobs] == [second["id"]]
    assert [tuple(place) for place in places] == [(39.0, -104.0, "Corrected park, Colorado")]
    assert pending_location(second["result"], places) == ("Corrected park, Colorado", coordinate)
    assert review.gallery.location_from_coordinates(coordinate) == "Corrected park, Colorado"
    assert store.jobs(agent, ("review",))[0]["result"]["gps_city"] == "Corrected park, Colorado"
    assert process_next(store, {}, [])  # Prepare the move and verify the source snapshot.
    assert process_next(store, {}, [])
    corrected = root / "2020" / "Locations" / "Corrected park, Colorado" / "a.jpg"
    assert not custom.exists()
    assert keywords(corrected) == ["Corrected park", "Colorado"]
    assert photo_coordinates(corrected.read_bytes()) == photo_coordinates(nearby.read_bytes())


def test_gui_reviews_unknown_photos_without_gps_or_infers_a_shared_place_for_nearby_gps(tmp_path):
    root = tmp_path / "photos"
    no_gps = write_photo(root / "nested" / "a.jpg")
    gps = gps_tags((48, 52, 36), "S", (123, 23, 36), "W")
    write_photo(root / "nested" / "b.jpg", gps)
    write_photo(root / "nested" / "c.jpg", gps)
    path = tmp_path / "agents.sqlite3"
    store = AgentStore(path)
    review = PhotoLocationReview(store)
    app = AppTest.from_string(
        "from agent_store import AgentStore\nfrom photo_location_review_ui import render_location_tool\n"
        f"render_location_tool(AgentStore({str(path)!r}))",
    ).run(timeout=15)
    app.text_input(key="location_tool_folder").set_value(str(root))
    next(button for button in app.button if button.label == "Scan locations").click().run()
    assert process_next(store, {}, [])
    app.run()
    next(field for field in app.text_input if field.label == "Location").set_value("Home, Colorado")
    next(button for button in app.button if button.label == "Save correction").click().run()
    assert not app.exception
    assert process_next(store, {}, [])
    assert process_next(store, {}, [])
    scan_id = review.latest_scans()[str(root)]["id"]
    remaining, places = review.pending(scan_id)
    assert not places and len(remaining) == 2
    with store.connect() as db:
        confirmed = json.loads(db.execute("SELECT result FROM jobs WHERE status = 'location_tool_reviewed'").fetchone()[0])
    assert Path(confirmed["path"]) == no_gps
    assert review.gallery.location_without_gps(confirmed["digest"]) == "Home, Colorado"
    next(field for field in app.text_input if field.label == "Location").set_value("Ocean waypoint")
    next(button for button in app.button if button.label == "Save correction").click().run()
    assert not app.exception
    field = next(field for field in app.text_input if field.label == "Location")
    assert field.value == "Ocean waypoint"
    next(button for button in app.button if button.label == "Confirm location").click().run()
    assert not review.pending(scan_id)[0]
    while process_next(store, {}, []):
        pass
    assert keywords(no_gps) == ["Home", "Colorado"]
    assert keywords(root / "nested" / "c.jpg") == ["Ocean waypoint"]


def test_bulk_correction_updates_only_unreviewed_matches_in_the_current_scan(tmp_path, monkeypatch):
    monkeypatch.setattr("photo_location_review.nearest_city", lambda *_: "Denver, Colorado")
    monkeypatch.setattr("photo_relocation.web_photo_url", lambda path: f"https://onedrive.live.com/?id=new-{path.stem}")
    db_path = tmp_path / "agents.sqlite3"
    store = AgentStore(db_path)
    review = PhotoLocationReview(store)
    root = tmp_path / "library"
    old = root / "2020" / "Locations" / "Original park, Colorado"
    nearby = gps_tags((39, 0, 1), "N", (104, 0, 0), "W")
    distant = gps_tags((35, 0, 1), "N", (104, 0, 0), "W")
    first = write_photo(old / "a.jpg", nearby)
    second = write_photo(old / "b.jpg", nearby)
    confirmed = write_photo(old / "confirmed.jpg", nearby)
    different_place = write_photo(old / "distant.jpg", distant)
    person = old.parents[1] / "People" / "Maya"
    person.mkdir(parents=True)
    for photo in (first, second):
        _, shortcut = shortcut_paths(photo, person)
        shortcut.write_bytes(cloud_shortcut(photo, person, f"https://onedrive.live.com/?id=old-{photo.stem}"))
    unrelated_scan = tmp_path / "other"
    write_photo(unrelated_scan / "outside.jpg", nearby)
    with store.connect() as db:
        db.executemany("INSERT INTO shared_photo_places VALUES (?, ?, ?)",
                       [(39.0, -104.0, old.name), (35.0, -104.0, old.name)])
    assert review.queue_folder(str(root)) and process_next(store, {}, [])
    assert review.queue_folder(str(unrelated_scan)) and process_next(store, {}, [])
    scans = review.latest_scans()
    scan_id = scans[str(root)]["id"]
    jobs, places = review.pending(scan_id)
    completed = next(job for job in jobs if job["result"]["path"] == str(confirmed))
    assert review.decide(completed, pending_location(completed["result"], places), "", modified=False) == 1

    app = AppTest.from_string(
        "from agent_store import AgentStore\nfrom photo_location_review_ui import render_location_tool\n"
        f"render_location_tool(AgentStore({str(db_path)!r}))",
    ).run(timeout=15)
    app.selectbox(key="location_tool_results").select(str(root)).run()
    next(field for field in app.text_input if field.label == "Location").set_value("Corrected park, Colorado")
    next(box for box in app.checkbox if box.label.startswith("Apply to all unreviewed photos")).check()
    next(button for button in app.button if button.label == "Save correction").click().run()
    assert not app.exception
    assert app.success[0].value == "Queued the correction for 2 photos."
    assert review.correction_counts(scan_id) == {"queued": 2}
    assert not review.corrections(scans[str(unrelated_scan)]["id"])
    assert {job["result"]["path"] for job in review.pending(scan_id)[0]} == {str(different_place)}

    while process_next(store, {}, []):
        pass
    assert review.correction_counts(scan_id) == {"location_tool_reviewed": 2}
    destination = old.parent / "Corrected park, Colorado"
    assert {photo.name for photo in destination.iterdir()} == {"a.jpg", second.name}
    assert keywords(destination / second.name) == ["Corrected park", "Colorado"]
    for photo in (first, second):
        _, shortcut = shortcut_paths(photo, person)
        assert shortcut_target(shortcut) == destination / photo.name
        assert f"id=new-{photo.stem}" in shortcut.read_text()
    assert confirmed.is_file() and different_place.is_file()
    assert review.gallery.location_from_coordinates((35.0, -104.0)) == old.name
    assert review.gallery.location_from_coordinates((39.0, -104.0)) == "Corrected park, Colorado"


@pytest.mark.skipif(os.name != "nt", reason="Requires native Windows shortcuts")
def test_move_preserves_people_and_waits_for_the_new_onedrive_url(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_store.MAX_ATTEMPTS", 1)
    store = AgentStore(tmp_path / "agents.sqlite3")
    review = PhotoLocationReview(store)
    root = tmp_path / "archive"
    library = root / "2020"
    old = write_photo(library / "Locations" / "Previous, Colorado" / "A.jpg")
    old.write_bytes(embed_keywords(old.read_bytes(), ["Previous", "Colorado", "Maya", "garden"]))
    occupied = write_photo(library / "Locations" / "Corrected, Colorado" / old.name)
    other_bytes = occupied.read_bytes()
    old_url = "https://onedrive.live.com/?id=old"
    new_url = "https://onedrive.live.com/?id=new"
    local, cloud = write_shortcuts(old, library / "People" / "Maya", old_url)
    hardlink = library / "People" / "Jordan" / old.name
    hardlink.parent.mkdir()
    hardlink.hardlink_to(old)
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    agent = store.create_agent(PHOTO_KIND, "Library", photo_settings(str(incoming), str(root)))
    store.enqueue(agent, [(str(incoming / old.name), "1")])
    export = store.claim([agent])
    store.transition(export["id"], "running", "done", {
        "outputs": list(map(str, (old, local, cloud, hardlink))), "city": "Previous, Colorado",
        "tags": ["Maya"], "descriptive_tags": ["garden"], "embedded_sha256": "previous",
    })
    assert review.queue_folder(str(old.parent))
    assert process_next(store, {}, [])
    scan = review.latest_scans()[str(old.parent)]
    (job,), places = review.pending(scan["id"])
    assert review.decide(job, pending_location(job["result"], places), "Corrected, Colorado", modified=True)
    assert process_next(store, {}, [])
    monkeypatch.setattr("photo_relocation.web_photo_url", lambda _: None)
    assert process_next(store, {}, [])
    correction, = review.corrections(scan["id"])
    assert correction["status"] == "failed"
    destination = Path(correction["result"]["relocation"]["target"])
    assert destination.parent == occupied.parent and destination != occupied
    assert old.exists() and shortcut_target(local) == shortcut_target(cloud) == old
    assert hardlink.samefile(old)

    late = library / "People" / "Taylor" / old.name
    late.parent.mkdir()
    late.hardlink_to(old)
    monkeypatch.setattr("photo_relocation.web_photo_url", lambda path: new_url if path == destination else None)
    store.retry(correction["id"])
    assert process_next(store, {}, [])  # Persist the link added while OneDrive was syncing.
    assert process_next(store, {}, [])
    assert not old.exists() and occupied.read_bytes() == other_bytes
    assert keywords(destination) == ["Maya", "garden", "Corrected", "Colorado"]
    exported, = store.jobs(agent, ("done",))
    primary, new_local, new_cloud, new_hardlink, new_late = map(Path, exported["result"]["outputs"])
    assert primary == shortcut_target(new_local) == shortcut_target(new_cloud) == destination
    assert new_url in new_cloud.read_text()
    assert new_hardlink.samefile(destination) and new_late.samefile(destination)
    assert not any(path.exists() for path in (local, cloud, hardlink, late))
