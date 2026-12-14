from hashlib import sha256
from datetime import date, datetime
from pathlib import Path

import agent_store
from PIL import Image
from pyexiv2 import ImageData
import pytest
from streamlit.proto.WidgetStates_pb2 import WidgetState
from streamlit.testing.v1 import AppTest
from streamlit.testing.v1.element_tree import Selectbox

from agent_worker import process_next
from photo_agent import PHOTO_KIND, PhotoGallery, PhotoOrganizer, photo_settings, version
from daily_agent import BRIEF_VERSION, DAILY_KIND, DailyState, daily_settings
from document_agent import DOCUMENT_KIND, DocumentHistory, document_settings
from email_agent import mail_settings
from file_lock import acquire_file_lock
from mail_state import MAIL_KIND, MailState

APP_PATH = Path(__file__).resolve().parents[1] / "app.py"


def test_agent_status_controls_and_settings_navigation(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_store, "DATA_DIR", tmp_path / "state")
    monkeypatch.setattr(agent_store, "MAX_ATTEMPTS", 1)
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    output = tmp_path / "sorted"
    store = agent_store.AgentStore()
    photo = store.create_agent(PHOTO_KIND, "Holiday photos", photo_settings(str(incoming), str(output)))
    mail = store.create_agent(MAIL_KIND, "Personal inbox", mail_settings("imap", 0))
    document = store.create_agent(
        DOCUMENT_KIND, "Paperwork", document_settings(str(incoming), str(output), "Notes", "", "", "Notes", False),
    )
    planner = store.create_agent(DAILY_KIND, "Morning", daily_settings("UTC", "07:00"))
    store.set_enabled(planner, False)
    store.enqueue(photo, [("photo.jpg", "v1"), ("second.jpg", "v1")])
    active_photo = store.claim([photo])
    store.set_error(mail, "Inbox connection unavailable")
    store.enqueue(mail, [("message", "v1")])
    store.fail(store.claim([mail]), OSError("Mailbox update failed"))

    app = AppTest.from_file(APP_PATH, default_timeout=15).run()
    app.sidebar.radio[0].set_value("Agent Status").run()
    assert any("worker is offline" in warning.value for warning in app.warning)

    with store.worker_lock.open("a+b") as worker:
        acquire_file_lock(worker, blocking=False)
        next(button for button in app.button if button.label == "Refresh status").click().run()
        assert all(any(name == item.value for item in app.text)
                   for name in ("Holiday photos", "Personal inbox", "Paperwork", "Morning"))
        assert any("Photos · Processing" == item.value for item in app.caption)
        assert any("1 queued" in item.value for item in app.text)
        assert any("1 failed" in item.value for item in app.text)
        assert {item.value for item in app.error} == {
            "Inbox connection unavailable", "Latest job error · Mailbox update failed",
        }

        app.button(key=f"toggle_agent_{photo}").click().run()
        assert not store.get_agent(photo)["enabled"]
        assert any("Finishing current job" in item.value for item in app.caption)
        assert store.claim([photo]) is None
        assert store.transition(active_photo["id"], "running", "done", {})
        app.button(key=f"toggle_agent_{photo}").click().run()
        assert store.get_agent(photo)["enabled"]
        assert app.button(key=f"toggle_agent_{planner}").label == "Start agent"

        for agent_id, agent_type, key in (
            (photo, "Photos", "selected_agent"), (mail, "Email", "selected_mail_agent"),
            (document, "Documents", "selected_document_agent"),
            (planner, "Daily planner", "selected_daily_planner"),
        ):
            app.button(key=f"open_agent_settings_{agent_id}").click().run()
            assert not app.exception
            assert app.sidebar.radio[0].value == "Agents"
            assert app.radio(key="agent_type").value == agent_type
            assert app.selectbox(key=key).value == agent_id
            assert app.session_state[f"agent_tabs_{agent_id}"] == "Settings"
            app.sidebar.radio[0].set_value("Agent Status").run()

        app.button(key=f"delete_agent_{planner}").click().run()
        app.button(key=f"confirm_delete_{planner}").click().run()
        assert not app.exception
        assert app.sidebar.radio[0].value == "Agent Status"
        assert {agent["id"] for agent in store.agents()} == {photo, mail, document}


def test_create_and_pause_photo_agent_from_app(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_store, "DATA_DIR", tmp_path / "state")
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    output = tmp_path / "sorted"
    output.mkdir()
    app = AppTest.from_file(APP_PATH, default_timeout=15).run()
    app.sidebar.radio[0].set_value("Agents").run()

    next(field for field in app.text_input if field.label == "Agent name").set_value("Weekend photos")
    app.text_input(key="photo_input_folder").set_value(str(tmp_path)).run()
    app.button(key="browse_photo_input_folder").click().run()
    next(box for box in app.selectbox if box.label == "Open a subfolder").set_value(incoming.resolve()).run()
    app.button(key="use_photo_input_folder").click().run()
    assert app.text_input(key="photo_input_folder").value == str(incoming.resolve())

    app.button(key="browse_photo_output_folder").click().run()
    next(field for field in app.text_input if field.label == "Go to folder path").set_value(str(output))
    app.button(key="go_photo_output_folder").click().run()
    app.button(key="use_photo_output_folder").click().run()
    assert app.text_input(key="photo_output_folder").value == str(output.resolve())
    next(button for button in app.button if button.label == "Create Agent").click().run()

    assert not app.exception
    store = agent_store.AgentStore()
    agent, = store.agents()
    assert agent["name"] == "Weekend photos"
    assert agent["enabled"]
    assert agent["settings"]["automatic"]
    assert not agent["settings"].get("recycle_originals", False)
    assert agent["settings"]["visual_tags_since"] is None
    assert "categories" not in agent["settings"]
    assert "Subject categories" not in {field.label for field in app.text_area}
    assert agent["settings"]["source"] == str(incoming.resolve())
    assert agent["settings"]["output"] == str(output.resolve())

    next(box for box in app.checkbox if box.label == "Monitor the input folder").uncheck()
    next(button for button in app.button if button.label == "Save settings").click().run()
    assert not app.exception
    assert not store.get_agent(agent["id"])["enabled"]


def test_photo_recycling_requires_confirmation(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_store, "DATA_DIR", tmp_path / "state")
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    store = agent_store.AgentStore()
    settings = photo_settings(str(incoming), str(tmp_path / "sorted"))
    agent_id = store.create_agent(PHOTO_KIND, "Photos", settings)
    recycle_key = f"photo_recycle_{agent_id}"

    app = AppTest.from_file(APP_PATH, default_timeout=15).run()
    app.sidebar.radio[0].set_value("Agents").run()
    app.checkbox(key=recycle_key).check()
    next(button for button in app.button if button.label == "Save settings").click().run()
    assert not store.get_agent(agent_id)["settings"].get("recycle_originals")
    assert any("Recycle Bin" in item.value for item in app.warning)
    app.button(key=f"cancel_recycling_{agent_id}").click().run()
    assert not app.checkbox(key=recycle_key).value
    assert not store.get_agent(agent_id)["settings"].get("recycle_originals")

    app.checkbox(key=recycle_key).check()
    next(button for button in app.button if button.label == "Save settings").click().run()
    app.button(key=f"enable_recycling_{agent_id}").click().run()
    assert not app.exception
    assert store.get_agent(agent_id)["settings"]["recycle_originals"]
    assert app.checkbox(key=recycle_key).value

    app.checkbox(key=recycle_key).uncheck()
    next(button for button in app.button if button.label == "Save settings").click().run()
    assert not app.exception
    assert not store.get_agent(agent_id)["settings"]["recycle_originals"]


def test_creating_a_photo_agent_with_recycling_requires_confirmation(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_store, "DATA_DIR", tmp_path / "state")
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    store = agent_store.AgentStore()
    app = AppTest.from_file(APP_PATH, default_timeout=15).run()
    app.sidebar.radio[0].set_value("Agents").run()
    app.text_input(key="photo_input_folder").set_value(str(incoming))
    app.text_input(key="photo_output_folder").set_value(str(tmp_path / "sorted"))
    app.checkbox(key="create_photo_recycle").check()
    next(button for button in app.button if button.label == "Create Agent").click().run()
    assert store.agents() == []
    app.button(key="cancel_recycling_create").click().run()
    assert store.agents() == []
    assert not app.checkbox(key="create_photo_recycle").value

    app.checkbox(key="create_photo_visual_tags").check().run()
    next(field for field in app.text_input if field.label == "Vision model for this agent").set_value("local-vision")
    app.checkbox(key="create_photo_recycle").check()
    next(button for button in app.button if button.label == "Create Agent").click().run()
    app.button(key="enable_recycling_create").click().run()
    assert not app.exception
    agent, = store.agents()
    assert agent["enabled"] and agent["settings"]["automatic"] and agent["settings"]["recycle_originals"]
    assert agent["settings"]["visual_tags_since"] is not None
    assert agent["settings"]["vision_model"] == "local-vision"
    assert not app.checkbox(key="create_photo_recycle").value


def test_photo_visual_tag_setting_starts_off_and_records_a_cutoff(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_store, "DATA_DIR", tmp_path / "state")
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    store = agent_store.AgentStore()
    settings = photo_settings(str(incoming), str(tmp_path / "sorted"))
    agent_id = store.create_agent(PHOTO_KIND, "Old photos", settings)
    store.enqueue(agent_id, [("older.jpg", "v1")])
    queued, = store.jobs(agent_id, ("queued",))

    app = AppTest.from_file(APP_PATH, default_timeout=15).run()
    app.sidebar.radio[0].set_value("Agents").run()
    checkbox = f"photo_visual_tags_{agent_id}"
    assert not app.checkbox(key=checkbox).value
    app.checkbox(key=checkbox).check()
    next(button for button in app.button if button.label == "Save settings").click().run()
    assert any("Enter a local Ollama vision model" in error.value for error in app.error)
    next(field for field in app.text_input if field.label == "Local Ollama vision model").set_value("local-vision")
    next(button for button in app.button if button.label == "Save settings").click().run()
    assert not app.exception
    assert store.get_agent(agent_id)["settings"]["visual_tags_since"] > queued["discovered"]

def test_select_and_pause_a_photo_agent_with_a_duplicate_name(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_store, "DATA_DIR", tmp_path / "state")
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    store = agent_store.AgentStore()
    settings = photo_settings(str(incoming), str(tmp_path / "sorted"))
    ids = sorted(store.create_agent(PHOTO_KIND, f"Photos {number}", settings) for number in range(3))
    # Databases created before name validation can still contain duplicate names.
    with store.connect() as db:
        db.execute("UPDATE agents SET name = ?", ("Photo organizer",))

    app = AppTest.from_file(APP_PATH, default_timeout=15).run()
    app.sidebar.radio[0].set_value("Agents").run()
    dropdown = app.selectbox(key="selected_agent")
    assert len(set(dropdown.options)) == 3
    for agent_id in (ids[2], ids[1]):
        app.selectbox(key="selected_agent").set_value(agent_id).run()
        next(button for button in app.button if button.label == "Refresh status").click().run()
        assert app.selectbox(key="selected_agent").value == agent_id

    next(box for box in app.checkbox if box.label == "Monitor the input folder").uncheck()
    next(button for button in app.button if button.label == "Save settings").click().run()
    assert not app.exception
    assert [bool(store.get_agent(agent_id)["enabled"]) for agent_id in ids] == [True, False, True]

    app.button(key=f"delete_agent_{ids[1]}").click().run()
    assert any("Delete 2. Photo organizer?" == item.value for item in app.text)
    app.button(key=f"confirm_delete_{ids[1]}").click().run()
    assert not app.exception
    assert [agent["id"] for agent in store.agents()] == [ids[0], ids[2]]
    assert len(app.selectbox(key="selected_agent").options) == 2


@pytest.mark.parametrize(
    ("agent_type", "name_label", "submit_label"),
    [
        ("Photos", "Agent name", "Create Agent"),
        ("Email", "Agent name", "Create email organizer"),
        ("Documents", "Agent name", "Create document organizer"),
        ("Daily planner", "Planner name", "Create daily planner"),
    ],
)
def test_agent_creation_forms_reject_existing_names(monkeypatch, tmp_path, agent_type, name_label, submit_label):
    monkeypatch.setattr(agent_store, "DATA_DIR", tmp_path / "state")
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    output = tmp_path / "sorted"
    store = agent_store.AgentStore()
    existing = store.create_agent(PHOTO_KIND, "Caf\u00e9 Photos", photo_settings(str(incoming), str(output)))

    app = AppTest.from_file(APP_PATH, default_timeout=15).run()
    app.sidebar.radio[0].set_value("Agents").run()
    app.radio(key="agent_type").set_value(agent_type).run()
    for field in app.text_input:
        if field.label == name_label:
            field.set_value("  CAFE\u0301 PHOTOS  ")
        elif field.label in {"Input folder", "Watched folder"}:
            field.set_value(str(incoming))
        elif field.label in {"Output folder", "Organized folder"}:
            field.set_value(str(output))
    next(button for button in app.button if button.label == submit_label).click().run()

    assert not app.exception
    assert any("already exists. Choose a different name." in error.value for error in app.error)
    assert [agent["id"] for agent in store.agents()] == [existing]


def test_people_gui_saves_a_dated_preferred_name(tmp_path):
    from test_photo_agents import FakeFaces

    db_path = tmp_path / "agents.sqlite3"
    gallery = PhotoGallery(agent_store.AgentStore(db_path))
    gallery.enroll("Anna Ferguson", b"Maya", FakeFaces())
    app = AppTest.from_string(
        "from agent_ui import render_people\nfrom agent_store import AgentStore\n"
        "from photo_agent import PhotoGallery\n"
        f"render_people(PhotoGallery(AgentStore({str(db_path)!r})))",
    ).run(timeout=15)
    next(field for field in app.text_input if field.label == "Name from this date").set_value("Anna Goff")
    next(field for field in app.date_input if field.label == "Effective date").set_value(date(2026, 1, 1))
    next(button for button in app.button if button.label == "Save dated name").click().run()
    assert not app.exception and not app.error
    app.selectbox(key="photo_edit_name_date_anna ferguson").set_value("2026-01-01").run()
    next(field for field in app.date_input if field.label == "Effective date").set_value(date(2026, 6, 20))
    next(button for button in app.button if button.label == "Save dated name").click().run()
    assert not app.exception and not app.error
    assert gallery.apply_person_names({"tags": ["Anna Ferguson"], "capture_date": "2026-06-20"})["tags"] == ["Anna Goff"]
    before = gallery.apply_person_names({"tags": ["Anna Goff"], "capture_date": "2026-06-19"})
    assert before["tags"] == ["Anna Ferguson"] and not before["person_aliases"]


def test_review_accepts_a_name_for_a_photo_face(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_store, "DATA_DIR", tmp_path / "state")
    incoming = (tmp_path / "incoming").resolve()
    incoming.mkdir()
    photo = incoming / "group.jpg"
    other_photo = incoming / "second.jpg"
    Image.new("RGB", (64, 64), "white").save(photo)
    Image.new("RGB", (64, 64), "gray").save(other_photo)

    class ReferenceModel:
        def faces(self, _data):
            return [([0, 0, 1, 1], [1, 0])]

    store = agent_store.AgentStore()
    settings = photo_settings(str(incoming), str(tmp_path / "sorted")) | {
        "visual_tags_since": 0, "vision_model": "local-vision",
    }
    agent_id = store.create_agent(PHOTO_KIND, "Test photos", settings)
    PhotoGallery(store).enroll("Maya", b"sample", ReferenceModel())
    jobs = {}
    for path in (photo, other_photo):
        store.enqueue(agent_id, [(str(path), version(path.stat()))])
        job = store.claim([agent_id])
        jobs[path] = job["id"]
        face_count = 8 if path == photo else 1
        store.transition(job["id"], "running", "review", {
            "sha256": sha256(path.read_bytes()).hexdigest(),
            "faces": [
                {"box": [0, index / face_count, 1, (index + 1) / face_count], "name": None,
                 "suggestion": None, "score": None, "embedding": [0, 1]}
                for index in range(face_count)
            ],
            "suggested_categories": ["Miscellaneous"],
            "gps_city": "Denver, Colorado" if path == photo else None,
            "suggested_tags": ["Denver", "Colorado", "sunset"] if path == photo else [],
        })

    app = AppTest.from_file(APP_PATH, default_timeout=15).run()
    app.sidebar.radio[0].set_value("Agents").run()
    assert not app.exception
    review_labels = [getattr(item, "label", None) for item in app._tree]
    assert review_labels.index("Descriptive tags") < review_labels.index("Face 1")
    next(box for box in app.selectbox if box.label == "Face 1").set_value("Maya").run()
    city_key = f"review_city_{jobs[photo]}"
    assert app.text_input(key=city_key).value == "Denver, Colorado"
    app.text_input(key=city_key).set_value("Lakewood, Colorado").run()
    tag_box = app.text_area(key=f"review_descriptive_tags_{jobs[photo]}")
    assert tag_box.value == "sunset"
    tag_box.set_value("beach\nBeach\n evening light ").run()
    next(button for button in app.button if button.label == "Refresh status").click().run()
    assert next(box for box in app.selectbox if box.label == "Face 1").value == "Maya"
    assert store.counts(agent_id) == {"review": 2}
    next(box for box in app.selectbox if box.label == "Photo awaiting review").set_value(jobs[other_photo]).run()
    assert next(box for box in app.selectbox if box.label == "Face 1").value is None
    next(box for box in app.selectbox if box.label == "Photo awaiting review").set_value(jobs[photo]).run()
    assert next(box for box in app.selectbox if box.label == "Face 1").value == "Maya"
    assert "Subject categories" not in {box.label for box in app.multiselect}
    assert app.text_input(key=city_key).value == "Lakewood, Colorado"
    assert app.text_area(key=f"review_descriptive_tags_{jobs[photo]}").value == "beach\nBeach\n evening light "
    assert "Match again with current references" not in {button.label for button in app.button}
    extra_tags = [f"Family keyword {number}" for number in range(1, 14)]
    app.text_area(key=f"review_descriptive_tags_{jobs[photo]}").set_value("\n".join([
        "beach", "Beach", " evening light ", *extra_tags,
    ]))
    app.button(key=f"save_photo_{jobs[photo]}").click().run()

    assert not app.exception
    queued = {job["id"]: job for job in store.jobs(agent_id, ("queued",))}
    reviewed = queued[jobs[photo]]
    assert queued[jobs[other_photo]]["result"]["refresh_faces"]
    assert reviewed["result"]["tags"] == ["Maya"]
    assert reviewed["result"]["descriptive_tags"] == ["beach", "evening light", *extra_tags]
    assert reviewed["result"]["city"] == "Lakewood, Colorado"
    assert reviewed["result"]["reviewed"]
    assert "embedding" not in reviewed["result"]["faces"][0]
    assert PhotoGallery(store).people() == {"Maya": 2}

    organizer = PhotoOrganizer(store)
    organizer.model = ReferenceModel()
    assert process_next(store, {PHOTO_KIND: organizer}, [agent_id])
    assert process_next(store, {PHOTO_KIND: organizer}, [agent_id])
    completed, = store.jobs(agent_id, ("done",))
    with ImageData(Path(completed["result"]["outputs"][0]).read_bytes()) as image:
        assert image.read_xmp()["Xmp.dc.subject"] == [
            "Lakewood", "Colorado", "Maya", "beach", "evening light", *extra_tags,
        ]
    app.run()

    # AppTest only serializes existing options. Send typed names as the browser does.
    original_widget_state = Selectbox._widget_state

    def widget_state(box):
        if box.proto.accept_new_options and box.value and box.value not in box.options:
            return WidgetState(id=box.id, string_value=box.value)
        return original_widget_state.fget(box)

    monkeypatch.setattr(Selectbox, "_widget_state", property(widget_state))
    box = app.selectbox(key=f"review_face_{jobs[other_photo]}_1")
    assert box.proto.accept_new_options
    box.set_value("  Evelyn  ").run()
    next(button for button in app.button if button.label == "Refresh status").click().run()
    assert app.selectbox(key=f"review_face_{jobs[other_photo]}_1").value == "  Evelyn  "
    app.button(key=f"save_photo_{jobs[other_photo]}").click().run()
    assert not app.exception
    approved = {job["id"]: job["result"] for job in store.jobs(agent_id, ("queued",))}
    assert approved[jobs[other_photo]]["tags"] == ["Evelyn"]
    assert PhotoGallery(store).people() == {"Evelyn": 1, "Maya": 2}


def test_review_keeps_the_open_photo_during_background_matching(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_store, "DATA_DIR", tmp_path / "state")
    incoming = (tmp_path / "incoming").resolve()
    incoming.mkdir()
    store = agent_store.AgentStore()
    settings = photo_settings(str(incoming), str(tmp_path / "sorted")) | {"automatic": True}
    agent_id = store.create_agent(PHOTO_KIND, "Photos", settings)
    gallery = PhotoGallery(store)

    class ReferenceModel:
        def faces(self, _data):
            return [([0, 0, 1, 1], [1, 0])]

    gallery.enroll("Maya", b"maya-reference", ReferenceModel())
    revision, _ = gallery.reference_snapshot()
    first, second = [incoming / name for name in ("first.jpg", "second.jpg")]
    jobs = []
    for path in (first, second):
        Image.new("RGB", (16, 16), "green").save(path)
        store.enqueue(agent_id, [(str(path), version(path.stat()))])
        job = store.claim([agent_id])
        jobs.append(job["id"])
        store.transition(job["id"], "running", "review", {
            "sha256": sha256(path.read_bytes()).hexdigest(), "reference_revision": revision,
            "faces": [{"box": [0, 0, 1, 1], "name": None, "suggestion": None, "embedding": [0, 1]}],
        })

    app = AppTest.from_file(APP_PATH, default_timeout=15).run()
    app.sidebar.radio[0].set_value("Agents").run()
    selection = f"review_{agent_id}"
    assert app.selectbox(key=selection).value == jobs[0]
    gallery.enroll("Jordan", b"jordan-reference", ReferenceModel())
    assert store.counts(agent_id) == {"review": 1, "queued": 1}
    queued, = store.jobs(agent_id, ("queued",))
    assert queued["id"] == jobs[1]

    app.selectbox(key=f"review_face_{jobs[0]}_1").set_value("Maya").run()
    app.text_area(key=f"review_additional_people_{jobs[0]}").set_value("Taylor").run()
    gallery.refresh_reviews(agent_id)
    assert app.selectbox(key=selection).value == jobs[0]
    assert store.counts(agent_id) == {"review": 1, "queued": 1}
    assert "Taylor" not in gallery.people()
    app.button(key=f"save_photo_{jobs[0]}").click().run()
    assert not app.exception
    assert any("Saved changes for first.jpg" in item.value for item in app.success)
    saved = next(job for job in store.jobs(agent_id, ("queued",)) if job["id"] == jobs[0])
    assert saved["result"]["tags"] == ["Maya", "Taylor"]


def test_reset_photo_history_from_settings(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_store, "DATA_DIR", tmp_path / "state")
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    output = tmp_path / "sorted"
    output.mkdir()
    photo = incoming / "group.jpg"
    Image.new("RGB", (8, 8), "white").save(photo)
    copy = output / photo.name
    copy.write_bytes(photo.read_bytes())
    item = (str(photo.resolve()), version(photo.stat()))

    store = agent_store.AgentStore()
    settings = photo_settings(str(incoming), str(output)) | {"categories": ["Scenery"]}
    selected = store.create_agent(PHOTO_KIND, "First photos", settings)
    other = store.create_agent(PHOTO_KIND, "Second photos", settings)
    gallery = PhotoGallery(store)

    class ReferenceModel:
        def faces(self, _data):
            return [([0, 0, 1, 1], [1, 0])]

    gallery.enroll("Maya", b"sample", ReferenceModel())
    store.enqueue(selected, [item])
    store.enqueue(other, [item])
    running = store.claim([selected])

    app = AppTest.from_file(APP_PATH, default_timeout=15).run()
    app.sidebar.radio[0].set_value("Agents").run()
    app.button(key=f"reset_photo_history_{selected}").click().run()
    assert store.counts(selected) == {"running": 1}
    app.button(key=f"clear_photo_history_{selected}").click().run()
    assert any("processing a photo" in error.value for error in app.error)
    assert store.counts(selected) == {"running": 1}

    store.transition(running["id"], "running", "done", {"sha256": sha256(photo.read_bytes()).hexdigest()})
    app.button(key=f"cancel_photo_reset_{selected}").click().run()
    assert store.counts(selected) == {"done": 1}
    app.button(key=f"reset_photo_history_{selected}").click().run()
    app.button(key=f"clear_photo_history_{selected}").click().run()

    assert not app.exception
    assert store.counts(selected) == {}
    assert store.counts(other) == {"queued": 1}
    assert store.get_agent(selected)["settings"] == settings
    assert gallery.people() == {"Maya": 1}
    assert copy.read_bytes() == photo.read_bytes()
    store.enqueue(selected, [item])
    assert store.claim([selected])["id"] != running["id"]


def test_review_can_add_a_person_and_location_without_faces_or_gps(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_store, "DATA_DIR", tmp_path / "state")
    incoming = (tmp_path / "incoming").resolve()
    incoming.mkdir()
    photo = incoming / "trail.jpg"
    Image.new("RGB", (64, 64), "green").save(photo)
    output = (tmp_path / "sorted").resolve()
    store = agent_store.AgentStore()
    settings = photo_settings(str(incoming), str(output))
    agent_id = store.create_agent(PHOTO_KIND, "Hiking photos", settings)
    store.enqueue(agent_id, [(str(photo), version(photo.stat()))])
    job = store.claim([agent_id])
    result = {
        "sha256": sha256(photo.read_bytes()).hexdigest(), "faces": [], "gps_city": None,
        "suggested_categories": ["Miscellaneous"],
    }
    store.transition(job["id"], "running", "review", result)

    app = AppTest.from_file(APP_PATH, default_timeout=15).run()
    app.sidebar.radio[0].set_value("Agents").run()
    app.text_area(key=f"review_additional_people_{job['id']}").set_value("Taylor")
    app.text_input(key=f"review_city_{job['id']}").set_value("Rocky Mountain National Park")
    app.button(key=f"save_photo_{job['id']}").click().run()
    assert not app.exception
    assert PhotoGallery(store).people() == {"Taylor": 0}

    organizer = PhotoOrganizer(store)
    assert process_next(store, {PHOTO_KIND: organizer}, [agent_id])
    year, = output.iterdir()
    person, = (year / "People" / "Taylor").glob("*.jpg")
    place, = (year / "Locations" / "Rocky Mountain National Park").glob("*.jpg")
    assert person.samefile(place)
    assert {entry.name for entry in year.iterdir()} == {"People", "Locations", "Videos"}
    with ImageData(person.read_bytes()) as metadata:
        assert metadata.read_xmp()["Xmp.dc.subject"] == ["Rocky Mountain National Park", "Taylor"]


@pytest.mark.parametrize(
    ("label", "kind"),
    [("Photos", PHOTO_KIND), ("Email", MAIL_KIND), ("Documents", DOCUMENT_KIND), ("Daily planner", DAILY_KIND)],
)
def test_delete_agent_from_settings(monkeypatch, tmp_path, label, kind):
    monkeypatch.setattr(agent_store, "DATA_DIR", tmp_path / "state")
    incoming = tmp_path / "incoming"
    output = tmp_path / "sorted"
    incoming.mkdir()
    output.mkdir()
    original = incoming / "original.txt"
    existing_copy = output / "organized.txt"
    original.write_text("Original")
    existing_copy.write_text("Organized")
    settings = {
        PHOTO_KIND: photo_settings(str(incoming), str(output)),
        MAIL_KIND: mail_settings("imap", 0),
        DOCUMENT_KIND: document_settings(str(incoming), str(output), "Notes", "", "", "Notes", False),
        DAILY_KIND: daily_settings("UTC", "07:00"),
    }
    store = agent_store.AgentStore()
    agent_id = store.create_agent(kind, "Temporary agent", settings[kind])
    store.enqueue(agent_id, [(str(original), "v1")])
    running = store.claim([agent_id])

    gallery, mail, planner = PhotoGallery(store), MailState(store), DailyState(store)
    if kind == PHOTO_KIND:
        class ReferenceModel:
            def faces(self, _data):
                return [([0, 0, 1, 1], [1, 0])]

        gallery.enroll("Maya", b"sample", ReferenceModel())
    elif kind == MAIL_KIND:
        mail.bind(agent_id, "test", "test@example.com", {}, 0)
    elif kind == DAILY_KIND:
        planner.set_checked(agent_id, "2026-01-01", "test", True)

    app = AppTest.from_file(APP_PATH, default_timeout=15).run()
    app.sidebar.radio[0].set_value("Agents").run()
    app.radio(key="agent_type").set_value(label).run()
    app.button(key=f"delete_agent_{agent_id}").click().run()
    app.button(key=f"confirm_delete_{agent_id}").click().run()
    assert any("job in progress" in error.value for error in app.error)
    assert store.counts(agent_id) == {"running": 1}
    app.button(key=f"cancel_delete_{agent_id}").click().run()
    assert [agent["id"] for agent in store.agents()] == [agent_id]

    store.transition(running["id"], "running", "done", {})
    app.button(key=f"delete_agent_{agent_id}").click().run()
    app.button(key=f"confirm_delete_{agent_id}").click().run()

    assert not app.exception
    assert any("Deleted Temporary agent" in success.value for success in app.success)
    assert store.agents() == []
    store.enqueue(agent_id, [(str(original), "v2")])
    mail.save_page(agent_id, ["late-message"], {})
    assert store.counts(agent_id) == {}
    assert gallery.people() == ({"Maya": 1} if kind == PHOTO_KIND else {})
    assert mail.account(agent_id) is None
    assert planner.checked(agent_id, "2026-01-01") == set()
    assert original.read_text() == "Original"
    assert existing_copy.read_text() == "Organized"


@pytest.mark.parametrize(
    ("label", "provider", "connection_arg"),
    [("Gmail", "gmail", "--gmail-client-json"), ("IMAP", "imap", "--imap-host")],
)
def test_create_email_agent_and_set_its_model(monkeypatch, tmp_path, label, provider, connection_arg):
    monkeypatch.setattr(agent_store, "DATA_DIR", tmp_path / "state")
    app = AppTest.from_file(APP_PATH, default_timeout=15).run()
    app.sidebar.radio[0].set_value("Agents").run()
    next(radio for radio in app.radio if radio.label == "Agent type").set_value("Email").run()
    next(box for box in app.selectbox if box.label == "Mailbox provider").set_value(label)
    next(button for button in app.button if button.label == "Create email organizer").click().run()
    assert not app.exception
    store = agent_store.AgentStore()
    agent, = store.agents()
    assert agent["kind"] == MAIL_KIND
    assert agent["settings"]["provider"] == provider and not agent["settings"]["automatic"]
    assert any(connection_arg in code.value for code in app.code)

    next(field for field in app.text_input if field.label == "Local Ollama text model").set_value("mistral")
    next(button for button in app.button if button.label == "Save email settings").click().run()
    assert not app.exception
    assert store.get_agent(agent["id"])["settings"]["model"] == "mistral"


def test_today_creates_planner_and_displays_appointments(monkeypatch):
    now = datetime.now().astimezone()
    monkeypatch.setattr("daily_ui.local_now", lambda _settings: now)
    app = AppTest.from_file(APP_PATH, default_timeout=15).run()
    app.sidebar.radio[0].set_value("Today").run()
    next(field for field in app.text_input if field.label == "Time zone").set_value("UTC")
    next(button for button in app.button if button.label == "Create daily planner").click().run()
    assert not app.exception

    store = agent_store.AgentStore()
    agent, = store.agents()
    assert agent["kind"] == DAILY_KIND
    day = now.date().isoformat()
    state = DailyState(store)
    state.refresh(agent["id"], day)
    job = store.claim([agent["id"]])
    assert job["version"] == BRIEF_VERSION
    store.transition(job["id"], "running", "done", {
        "generated": 1, "email_count": 0, "photo_count": 0, "calendar_count": 1,
        "calendar_errors": [],
        "appointments": [{
            "title": "Dentist", "all_day": True, "source": "Calendar", "location": "",
            "provider": "outlook", "url": "https://outlook.live.com/calendar/",
            "key": "appointment", "start": day, "end": day,
        }],
    })
    documents = store.create_agent(DOCUMENT_KIND, "Documents", {})
    store.enqueue(documents, [("unfiled.pdf", "source-v1")])
    doc_job = store.claim([documents])
    store.transition(doc_job["id"], "running", "review", {"reason": "Choose a category."})
    app.run()
    assert not app.exception
    assert any("Dentist" in item.value for item in app.text)
    assert any("unfiled.pdf" in item.value for item in app.text)
    next(box for box in app.checkbox if box.label == "Done").check().run()
    assert not app.exception
    assert state.checked(agent["id"], day) == {"appointment"}
    assert not any("Dentist" in item.value for item in app.text)


def test_document_agent_form_saves_folders_and_exemptions(tmp_path):
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    output = incoming / "Organized"
    app = AppTest.from_file(APP_PATH, default_timeout=15).run()
    app.sidebar.radio[0].set_value("Agents").run()
    next(radio for radio in app.radio if radio.label == "Agent type").set_value("Documents").run()

    next(field for field in app.text_input if field.label == "Watched folder").set_value(str(incoming))
    next(field for field in app.text_input if field.label == "Organized folder").set_value(str(output))
    next(field for field in app.text_area if field.label == "Exempt folders").set_value("Projects/Active")
    next(button for button in app.button if button.label == "Create document organizer").click().run()
    assert not app.exception
    agent, = agent_store.AgentStore().agents()
    assert agent["kind"] == DOCUMENT_KIND
    assert agent["settings"]["output"] == str(output.resolve())
    assert agent["settings"]["exempt"] == ["Projects/Active"]
    assert agent["settings"]["automatic"]

    store = agent_store.AgentStore()
    original = str(incoming / "invoice.txt")
    store.enqueue(agent["id"], [(original, "moved-version")])
    move = store.claim([agent["id"]])
    store.transition(move["id"], "running", "done", {
        "copied": True, "destination": str(output / "Invoices" / "invoice.txt"),
        "sha256": sha256(b"invoice").hexdigest(), "note": "Document moved.",
    })
    app.run()
    next(button for button in app.button if button.label == "Undo move").click().run()
    assert not app.exception
    assert DocumentHistory(store).undo_statuses(agent["id"]) == {move["id"]: "queued"}
