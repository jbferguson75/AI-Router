from io import BytesIO
from pathlib import Path
import time

from PIL import Image, ImageDraw
import pytest
from streamlit.testing.v1 import AppTest

import agent_store
from agent_store import AgentStore, TOOL_QUEUE_ID
from agent_worker import process_next
from photo_agent import PHOTO_KIND, PhotoOrganizer, embed_keywords, photo_settings
from photo_deletion import KEPT, RECYCLED, REVIEW, PhotoDeletionReview


@pytest.fixture
def library(tmp_path):
    source = tmp_path / "incoming"
    source.mkdir()
    root = (tmp_path / "library").resolve()
    store = AgentStore(tmp_path / "state" / "agents.sqlite3")
    agent_id = store.create_agent(PHOTO_KIND, "Archive", photo_settings(str(source), str(root)))
    return store, store.get_agent(agent_id), root


def photo(root, year, name, *, color="green", tags=(), dimensions=(32, 24)):
    output = root / str(year) / "Locations" / "Unknown" / name
    output.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", dimensions, color)
    ImageDraw.Draw(image).rectangle((0, 0, image.width // 2 - 1, image.height // 2 - 1), fill="white")
    data = BytesIO()
    image.save(data, "PNG")
    output.write_bytes(embed_keywords(data.getvalue(), tags) if tags else data.getvalue())
    return output


def process(store):
    # Deletion review can run against the destination without a successful input scan.
    return process_next(store, {PHOTO_KIND: PhotoOrganizer(store)}, [])


def proposals(review, agent):
    return review.jobs(agent["id"], (REVIEW,))


def choose(review, job, *, recycle):
    return review.decide(job["agent_id"], job["id"], job["result"]["scan"], recycle=recycle)


def test_rescan_scope_keep_and_recheck(library):
    store, agent, root = library
    review = PhotoDeletionReview(store)
    first = photo(root, 2001, "a.png")
    second = photo(root, 2001, "b.png")
    later = photo(root, 2005, "c.png")

    assert review.queue_scan(agent, "2001", "", False)
    assert not review.queue_scan(agent, None, "", False)
    assert process(store)
    candidate, = proposals(review, agent)
    assert Path(candidate["result"]["path"]) == second
    assert Path(candidate["result"]["comparison"]["path"]) == first
    assert choose(review, candidate, recycle=False)
    assert review.jobs(agent["id"], (KEPT,))

    assert review.queue_scan(agent, "2001", "", False)
    assert process(store)
    assert not proposals(review, agent)

    assert review.queue_scan(agent, None, "", True)
    assert process(store)
    found = proposals(review, agent)
    assert len(found) == 2
    assert any(job["result"]["path"] == str(second) for job in found)
    assert not choose(review, candidate, recycle=True)
    assert all(path.exists() for path in (first, second, later))


def test_near_duplicate_prefers_larger_version(library):
    store, agent, root = library
    small = photo(root, 1982, "small.png", dimensions=(32, 24))
    large = photo(root, 1982, "large.png", dimensions=(128, 96))
    review = PhotoDeletionReview(store)
    assert review.queue_scan(agent, None, "", False)
    assert process(store)
    candidate, = proposals(review, agent)
    assert candidate["result"]["path"] == str(small)
    assert candidate["result"]["comparison"]["path"] == str(large)
    assert "near-duplicate" in candidate["result"]["reason"]


@pytest.mark.parametrize(("assessment", "reason"), [
    ({"issue": "dark", "evidence": []}, "Almost entirely dark"),
    ({"issue": "price_check", "evidence": ["Shelf price fills the frame", "A product barcode is visible"]},
     "Possible price check or shopping reference\nShelf price fills the frame\nA product barcode is visible"),
    ({"issue": "screenshot", "evidence": ["Browser controls are visible"]}, ""),
    ({"issue": "logistics", "evidence": ["Pickup instructions", "pickup instructions."]}, ""),
    ({"issue": "none", "evidence": []}, ""),
])
def test_model_review_uses_tags_and_requires_two_clues_for_temporary_photos(library, monkeypatch, assessment, reason):
    store, agent, root = library
    copy = photo(root, 2002, "dark.png", color="black", tags=["holiday"])
    calls = []

    def assess(model, capability, schema, message):
        calls.append((model, capability, schema, message))
        return assessment

    monkeypatch.setattr("photo_deletion.structured_chat", assess)
    review = PhotoDeletionReview(store)
    assert review.queue_scan(agent, None, "local-vision", False)
    assert process(store)
    assert process(store)
    assert calls[0][:2] == ("local-vision", "vision")
    assert {"screenshot", "price_check", "logistics", "reference"} <= set(calls[0][2]["properties"]["issue"]["enum"])
    assert "holiday" in calls[0][3]["content"]
    assert "receipts" in calls[0][3]["content"]
    assert calls[0][3]["images"]
    if reason:
        candidate, = proposals(review, agent)
        assert candidate["result"]["path"] == str(copy)
        assert candidate["result"]["reason"] == reason
    else:
        assert not proposals(review, agent)


def test_recycle_resumes_after_link_failure_and_keeps_source_history(library, monkeypatch):
    store, agent, root = library
    primary = photo(root, 2003, "b.png")
    reference = photo(root, 2003, "a.png")
    source = Path(agent["settings"]["source"]) / "original.png"
    source.write_bytes(primary.read_bytes())
    store.enqueue(agent["id"], [(str(source), "v1")])
    original = store.claim([agent["id"]])
    store.transition(original["id"], "running", "done", {"sha256": "source-hash", "outputs": [str(primary)]})

    people = root / "2003" / "People"
    first = people / "Alex" / "b.png"
    second = people / "Robin" / "renamed.png"
    unrelated = people / "Neighbor" / "b.png"
    for link in (first, second, unrelated):
        link.parent.mkdir(parents=True)
    first.hardlink_to(primary)
    second.hardlink_to(primary)
    unrelated.write_bytes(reference.read_bytes())
    review = PhotoDeletionReview(store)
    assert review.queue_folder(str(root / "2003" / "Locations"), "", False)
    assert process(store)
    candidate, = review.jobs(TOOL_QUEUE_ID, (REVIEW,))
    assert choose(review, candidate, recycle=True)

    moved = []

    def recycle(target):
        if target == second and moved == [first]:
            moved.append(None)
            raise OSError("Recycle Bin temporarily unavailable")
        moved.append(target)
        target.unlink()

    monkeypatch.setattr("photo_deletion.recycle_source", recycle)
    assert process(store)  # Store the plan before moving anything.
    assert not moved
    assert process(store)
    assert moved == [first, None]
    assert primary.exists() and second.exists()
    deadline = time.time() + 10
    with monkeypatch.context() as clock:
        clock.setattr("agent_store.time.time", lambda: deadline)
        assert process(store)
    assert moved == [first, None, second, primary]
    assert review.jobs(TOOL_QUEUE_ID, (RECYCLED,))
    assert reference.exists() and unrelated.exists() and source.exists()
    assert store.completed_version(agent["id"], str(source), "source-hash")


def test_recycle_refuses_replaced_links(library, monkeypatch):
    store, agent, root = library
    photo(root, 2000, "a.png")
    primary = photo(root, 2000, "b.png")
    link = root / "2000" / "People" / "Alex" / "b.png"
    link.parent.mkdir(parents=True)
    link.hardlink_to(primary)
    review = PhotoDeletionReview(store)
    assert review.queue_scan(agent, None, "", False)
    assert process(store)
    candidate, = proposals(review, agent)
    assert choose(review, candidate, recycle=True)
    assert process(store)
    link.unlink()
    link.write_bytes(b"replacement")
    monkeypatch.setattr("photo_deletion.recycle_source", lambda target: pytest.fail(f"Unexpected recycle: {target}"))
    assert process(store)
    pending, = review.jobs(agent["id"], ("queued",), action="recycle")
    assert "entry changed" in pending["error"]
    assert link.read_bytes() == b"replacement" and primary.exists()


def test_gui_scan_keep_and_confirm_recycle(library, monkeypatch):
    store, agent, root = library
    monkeypatch.setattr(agent_store, "DATA_DIR", store.path.parent)
    store.set_enabled(agent["id"], False)
    root.mkdir()
    reference = root / "a.png"
    reference.write_bytes(photo(root.parent / "outside", 2010, "a.png").read_bytes())
    proposed = root / "folder" / "nested" / "b.png"
    proposed.parent.mkdir(parents=True)
    proposed.write_bytes(reference.read_bytes())
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=15).run()
    app.radio(key="main_page").set_value("Tools").run()
    app.text_input(key="deletion_scan_folder").set_value(str(root))
    next(button for button in app.button if button.label == "Scan for deletion proposals").click().run()
    assert not app.exception
    assert process_next(store, {}, [])
    review = PhotoDeletionReview(store)
    candidate, = review.jobs(TOOL_QUEUE_ID, (REVIEW,))
    assert candidate["result"]["path"] == str(proposed)
    assert candidate["result"]["comparison"]["path"] == str(reference)
    assert not process_next(store, {}, [])
    assert not any(entry["id"] == TOOL_QUEUE_ID for entry in store.agent_statuses())
    app.run()
    assert not any("unavailable" in caption.value for caption in app.caption)
    next(button for button in app.button if button.label == "Keep").click().run()
    assert review.jobs(TOOL_QUEUE_ID, (KEPT,))

    next(box for box in app.checkbox if box.label == "Recheck kept photos").check()
    next(button for button in app.button if button.label == "Scan for deletion proposals").click().run()
    assert process_next(store, {}, [])
    app.run()
    next(button for button in app.button if button.label == "Recycle").click().run()
    assert proposed.exists()
    assert review.jobs(TOOL_QUEUE_ID, (REVIEW,))
    next(button for button in app.button if button.label == "Send to Recycle Bin").click().run()
    assert proposed.exists() and not app.exception
    assert review.jobs(TOOL_QUEUE_ID, ("queued",), action="recycle")
    monkeypatch.setattr("photo_deletion.recycle_source", Path.unlink)
    assert process_next(store, {}, [])
    assert proposed.exists()
    assert process_next(store, {}, [])
    assert not proposed.exists() and reference.exists()
