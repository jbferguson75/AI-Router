"""Streamlit controls for local photo organizer agents."""

from datetime import date
from io import BytesIO
from pathlib import Path
import time
from uuid import uuid4

import streamlit as st

from agent_controls import agent_labels, agent_tabs_key, render_delete_agent, select_agent
from agent_store import AgentStore, PHOTO_PEOPLE_SYNC
from daily_ui import render_daily_planners
from document_ui import render_document_agents
from folder_picker import PICKER_KEY, folder_field, render_folder_picker
from mail_ui import render_mail_agents
from photo_agent import (
    EARLIEST_NAME_DATE, PHOTO_KIND, PhotoGallery, PhotoOrganizer, StalePhoto, photo_decision, photo_settings, read_source,
    visual_model,
)
from photo_faces import FaceModels, open_photo
from photo_locations import location_keywords, normalize_location_name
from photo_subjects import normalize_descriptive_tags


CREATE_RECYCLE_KEY = "create_photo_recycle"
CREATE_CONFIRM_KEY = "confirm_photo_creation"
RECYCLE_LABEL = "Recycle originals after verifying their copies"
RECYCLE_HELP = "Applies to photos. OneDrive can sync removals to other devices."
REVIEW_SESSION_KEY = "photo_review_session"


def render_agents():
    st.title("Agents")
    store = AgentStore()
    agent_type = st.radio("Agent type", ("Photos", "Email", "Documents", "Daily planner"),
                          horizontal=True, key="agent_type")
    if agent_type == "Email":
        render_mail_agents(store)
        return
    if agent_type == "Daily planner":
        render_daily_planners(store)
        return
    if agent_type == "Documents":
        render_document_agents(store)
        return
    agents = {agent["id"]: agent for agent in store.agents() if agent["kind"] == PHOTO_KIND}

    with st.expander("Create a photo organizer", expanded=not agents):
        render_photo_creation(store)

    if not agents:
        st.info("Create a photo organizer to begin.")
        return
    labels = agent_labels(agents.values())
    agent_id = select_agent("Photo organizer", labels, "selected_agent")
    agent = agents[agent_id]
    gallery = PhotoGallery(store)
    if agent["enabled"] and agent["error"]:
        st.error(agent["error"])
    st.button("Refresh status")
    counts = store.counts(agent_id, include_deletion=False)
    with st.grid(5, min_column_width=120):
        st.metric("Queued", counts.get("queued", 0) + counts.get("running", 0))
        st.metric("Needs review", counts.get("review", 0))
        st.metric("Completed", counts.get("done", 0))
        st.metric("Already recorded", store.recorded_photo_count(agent),
                  help="Files in this input folder recorded in the shared archive history, excluding files completed by this agent.")
        st.metric("Failed", counts.get("failed", 0))
    if waiting := counts.get("location_wait", 0):
        st.caption(f"{waiting} waiting for a nearby location to be named in Review.")

    review_tab, people_tab, activity_tab, settings_tab = st.tabs(
        ("Review", "People", "Activity", "Settings"), key=agent_tabs_key(agent_id), on_change="rerun",
    )
    with people_tab:
        render_people(gallery)
    with review_tab:
        if review_tab.open:
            render_review(store, agent, gallery)
        elif session_id := st.session_state.pop(REVIEW_SESSION_KEY, None):
            gallery.release_review_hold(session_id)
    with activity_tab:
        render_activity(store, agent_id)
    with settings_tab:
        render_settings(store, agent)
        render_delete_agent(store, agent, "selected_agent", labels[agent_id])


def render_photo_creation(store):
    name = st.text_input("Agent name", value="Photo organizer", max_chars=60)
    source = folder_field("Input folder", "photo_input_folder", "Choose an existing folder with photos or videos.")
    output = folder_field("Output folder", "photo_output_folder", "The worker creates a folder for each capture year here.")
    visual_tags = st.checkbox("Include model-generated visual tags", key="create_photo_visual_tags")
    model = st.text_input("Vision model for this agent", help="Name of an installed local Ollama vision model.") if visual_tags else ""
    recycle = st.checkbox(RECYCLE_LABEL, key=CREATE_RECYCLE_KEY, help=RECYCLE_HELP)

    def create(agent_name, settings):
        st.session_state["selected_agent"] = store.create_agent(PHOTO_KIND, agent_name, settings)
        st.session_state.pop(CREATE_RECYCLE_KEY, None)

    if st.button("Create Agent", type="primary"):
        try:
            if not name.strip():
                raise ValueError("Enter an agent name.")
            if visual_tags and not model.strip():
                raise ValueError("Enter a local Ollama vision model to generate visual tags.")
            settings = photo_settings(source, output) | {
                "automatic": True, "recycle_originals": recycle, "vision_model": model.strip(),
                "visual_tags_since": time.time() if visual_tags else None,
            }
            if recycle:
                st.session_state[CREATE_CONFIRM_KEY] = (name, settings)
            else:
                create(name, settings)
                st.rerun()
        except (OSError, ValueError) as error:
            st.error(str(error))
    if CREATE_CONFIRM_KEY in st.session_state:
        confirm_recycling(CREATE_CONFIRM_KEY, CREATE_RECYCLE_KEY, "create", "Create with recycling", create)
    elif st.session_state.get(PICKER_KEY):
        render_folder_picker()


def render_people(gallery):
    st.caption("Add clear reference photos with one face each. All photo agents share this local gallery.")
    with st.form("shared_photo_reference", clear_on_submit=True):
        name = st.text_input("Person's name", max_chars=60)
        uploads = st.file_uploader(
            "Reference photos", type=["jpg", "jpeg", "png", "webp", "bmp", "tif", "tiff"],
            accept_multiple_files=True,
        )
        if st.form_submit_button("Add reference photos"):
            if not uploads:
                st.error("Choose at least one reference photo.")
            else:
                try:
                    model = FaceModels()
                except Exception as error:
                    st.error(str(error))
                else:
                    for upload in uploads:
                        try:
                            gallery.enroll(name, upload.getvalue(), model)
                        except Exception as error:
                            st.error(f"{upload.name} · {error}")
                        else:
                            st.success(f"Added {upload.name}.")

    people = gallery.person_details()
    if not people:
        return
    if notice := st.session_state.pop("people_change_notice", None):
        st.success(notice)
    st.table([{"Preferred name": person["name"],
               "Aliases": ", ".join(PhotoGallery.names_for_date(person, None)[1]),
               "Reference photos": person["references"]} for person in people.values()])
    render_person_names(gallery, people)


def render_person_names(gallery, people):
    labels = {key: person["name"] for key, person in people.items()}
    person = select_agent("Person to edit", labels, "edit_photo_person")
    history = people[person]["name_dates"]
    with st.form(f"photo_names_{person}", clear_on_submit=True):
        preferred = st.text_input("Preferred name", value=labels[person], max_chars=60, disabled=bool(history))
        aliases = st.text_area("Add aliases", help="Enter one name per line. Previous names stay available as aliases.")
        if st.form_submit_button("Save names"):
            try:
                gallery.update_person(person, preferred, aliases.splitlines())
            except ValueError as error:
                st.error(str(error))
            else:
                st.session_state["people_change_notice"] = "Saved names. Any folder updates are queued in Activity."
                st.rerun()
    with st.expander("Name changes by photo date"):
        replace_date = None
        if history:
            st.text(f"Before the first name change · {history[EARLIEST_NAME_DATE]}")
            dates = [effective for effective in history if effective != EARLIEST_NAME_DATE]
            selection = f"photo_edit_name_date_{person}"
            if st.session_state.get(selection) not in dates:
                st.session_state.pop(selection, None)
            replace_date = st.selectbox("Name change", [None, *dates], key=selection,
                                        format_func=lambda option: f"{option} · {history[option]}" if option
                                        else "Add a name change")
        with st.form(f"photo_name_date_{person}_{replace_date}", clear_on_submit=True):
            earlier = None if history else st.text_input("Name for earlier photos", value=labels[person], max_chars=60)
            new_name = st.text_input("Name from this date", value=history.get(replace_date, ""), max_chars=60)
            effective = st.date_input("Effective date", value=date.fromisoformat(replace_date) if replace_date else None,
                                      min_value=date(1, 1, 2), max_value=date.max,
                                      help="Photos taken on or after this date use the new name.")
            if st.form_submit_button("Save dated name"):
                try:
                    gallery.set_name_from_date(person, new_name, effective, earlier=earlier, replace_date=replace_date)
                except ValueError as error:
                    st.error(str(error))
                else:
                    st.session_state["people_change_notice"] = "Saved the dated name for future photo tagging."
                    st.rerun()
    if len(people) < 2:
        return
    with st.expander("Merge people"):
        target = select_agent("Keep this person", labels, "photo_merge_target")
        candidates = {key: label for key, label in labels.items() if key != target}
        source = select_agent("Merge this person into the selected person", candidates, "photo_merge_source")
        confirmed = st.checkbox("These records are for the same person", key=f"confirm_photo_merge_{target}_{source}")
        if st.button("Merge people", disabled=not confirmed):
            try:
                gallery.merge_people(target, source)
            except ValueError as error:
                st.error(str(error))
            else:
                st.session_state["people_change_notice"] = (
                    f"Merged {labels[source]} into {labels[target]}. Folder updates are queued in Activity."
                )
                st.rerun()


def remember_photo_choice(drafts_key, job_id, field, widget_key):
    drafts = st.session_state.setdefault(drafts_key, {})
    drafts.setdefault(job_id, {})[field] = st.session_state[widget_key]


@st.fragment(run_every="30s")
def keep_review_open(gallery, job_id, session_id):
    gallery.renew_review_hold(job_id, session_id)


def render_review(store, agent, gallery):
    from PIL import ImageDraw

    agent_id = agent["id"]
    session_id = st.session_state.setdefault(REVIEW_SESSION_KEY, uuid4().hex)
    selection_key = f"review_{agent_id}"
    notice_key = f"review_saved_{agent_id}"
    if saved := st.session_state.pop(notice_key, None):
        st.success(f"Saved changes for {saved}.")

    jobs = {job["id"]: job for job in store.jobs(agent_id, ("review",), oldest_first=True)}
    current = st.session_state.get(selection_key)
    if current and current not in jobs:
        if held := gallery.hold_review(agent_id, current, session_id):
            jobs[current] = held
        else:
            st.session_state.pop(selection_key, None)
    if not jobs:
        gallery.release_review_hold(session_id)
        st.caption("There are no photos waiting for review.")
        return
    root = Path(agent["settings"]["source"])
    job_id = st.selectbox(
        "Photo awaiting review", list(jobs),
        format_func=lambda key: str(Path(jobs[key]["item"]).relative_to(root)),
        key=selection_key,
    )
    job = gallery.hold_review(agent_id, job_id, session_id)
    if job is None:
        st.info("This photo just finished background review. Use Refresh status to update the list.")
        return
    keep_review_open(gallery, job_id, session_id)
    result = job["result"]
    drafts_key = f"photo_review_drafts_{agent['id']}"
    drafts = st.session_state.setdefault(drafts_key, {})
    draft = drafts.get(job_id, {})
    try:
        data = read_source(agent, job)
        image = open_photo(data)
        if not result.get("capture_date"):
            result = result | {"capture_date": PhotoOrganizer.photo_date(agent, job, data).isoformat()}
            job = job | {"result": result}
    except (OSError, StalePhoto, ValueError) as error:
        st.error(str(error))
        if st.button("Dismiss unavailable photo", key=f"dismiss_{job_id}"):
            store.transition(job_id, "review", "skipped", {"note": str(error)})
            gallery.release_review_hold(session_id)
            drafts.pop(job_id, None)
            st.rerun()
        return
    save_column, skip_column = st.columns(2)
    save = save_column.button("Save", type="primary", key=f"save_photo_{job_id}")
    skip = skip_column.button("Skip photo", key=f"skip_photo_{job_id}")
    st.caption("Choose the names and add anyone else before clicking Save.")
    errors = st.container()

    editor, preview_column = st.columns([1, 2])
    with editor:
        chosen, assignments, tag_text, city_text = render_review_fields(agent, gallery, job, drafts_key, draft)

    image.thumbnail((900, 480))
    draw = ImageDraw.Draw(image)
    for index, face in enumerate(result["faces"], start=1):
        x1, y1, x2, y2 = face["box"]
        box = (int(x1 * image.width), int(y1 * image.height),
               int(x2 * image.width), int(y2 * image.height))
        draw.rectangle(box, outline="#f9c74f", width=3)
        draw.text((box[0] + 4, box[1] + 4), str(index), fill="white", stroke_width=2,
                  stroke_fill="black")
    preview = BytesIO()
    image.save(preview, format="PNG")
    preview_column.image(preview.getvalue(), width="content")

    if save:
        try:
            descriptive_tags = normalize_descriptive_tags(tag_text.splitlines())
            decision = photo_decision(
                agent, result, chosen, descriptive_tags, city=normalize_location_name(city_text),
            )
            if not gallery.save_review(job_id, decision, assignments, data):
                raise ValueError("This photo left Review while you were editing. Refresh status to see its current state.")
        except (StalePhoto, ValueError) as error:
            errors.error(str(error))
        else:
            drafts.pop(job_id, None)
            gallery.release_review_hold(session_id)
            st.session_state[notice_key] = Path(job["item"]).name
            st.rerun()
    if skip:
        store.transition(job_id, "review", "skipped", {"note": "Skipped in review."})
        drafts.pop(job_id, None)
        gallery.release_review_hold(session_id)
        st.rerun()


def render_review_fields(agent, gallery, job, drafts_key, draft):
    job_id, result = job["id"], job["result"]
    if result.get("location_prompt"):
        st.info("No location matched this photo’s GPS. Save a name to apply it to photos within 250 meters.")
    if analysis_error := result.get("analysis_error"):
        st.caption(f"Visual tags unavailable · {analysis_error}")
    gps_city = result.get("gps_city")
    tag_text = ""
    if visual_model(agent, job):
        tags_key = f"review_descriptive_tags_{job_id}"
        if tags_key not in st.session_state:
            tags = result.get("suggested_tags", [])
            if not result.get("year"):
                location_names = {name.casefold() for name in (*location_keywords(gps_city), gps_city or "")}
                tags = [tag for tag in tags if tag.casefold() not in location_names]
            st.session_state[tags_key] = draft.get("descriptive_tags", "\n".join(tags))
        tag_text = st.text_area(
            "Descriptive tags", key=tags_key, help="Edit the visual tags, one per line.",
            on_change=remember_photo_choice, args=(drafts_key, job_id, "descriptive_tags", tags_key),
        )

    city_key = f"review_city_{job_id}"
    if city_key not in st.session_state:
        st.session_state[city_key] = draft.get("city", gps_city or "")
    city_text = st.text_input(
        "Location", key=city_key,
        help="Type a city or place for the Locations folder. If the photo has GPS, edits teach all photo agents that place.",
        on_change=remember_photo_choice, args=(drafts_key, job_id, "city", city_key),
    )
    if result.get("location_error"):
        st.caption(f"City lookup unavailable · {result['location_error']}")

    people_key = f"review_additional_people_{job_id}"
    if people_key not in st.session_state:
        st.session_state[people_key] = draft.get("additional_people", "")
    people_text = st.text_area(
        "Additional people", key=people_key, help="Enter one name per line for people without a numbered face box.",
        on_change=remember_photo_choice, args=(drafts_key, job_id, "additional_people", people_key),
    )
    additional_people = [line.strip() for line in people_text.splitlines() if line.strip()]

    chosen, assignments = [], {}
    if faces := result["faces"]:
        with st.container(height=320 if len(faces) > 3 else "content", border=True):
            people_names = {}
            for person in gallery.person_details().values():
                chosen_name, _ = gallery.names_for_date(person, result.get("capture_date"))
                for name in (person["name"], *person["aliases"], *person["name_dates"].values()):
                    people_names[name] = chosen_name
            dated_faces = [face | {field: people_names.get(face.get(field), face.get(field))
                                  for field in ("name", "suggestion")} for face in faces]
            chosen, assignments = render_face_fields(dated_faces, list(people_names), job_id, drafts_key, draft)
    return [*chosen, *additional_people], assignments, tag_text, city_text


def render_face_fields(faces, people, job_id, drafts_key, draft):
    chosen, assignments = [], {}
    for index, face in enumerate(faces, start=1):
        suggested = face["suggestion"]
        if suggested:
            st.caption(f"Face {index} · Suggested match {suggested} · Similarity {face['score']:.2f}")
        face_key = f"review_face_{job_id}_{index}"
        if face_key not in st.session_state:
            st.session_state[face_key] = draft.get(index, face["name"] if face["name"] in people else None)
        name = st.selectbox(
        f"Face {index}", people, index=None, key=face_key, placeholder="Choose or type a name",
            accept_new_options=True,
            help="Press Enter to use a typed name. Choose Save to add its face reference.",
            on_change=remember_photo_choice, args=(drafts_key, job_id, index, face_key),
        )
        if name:
            chosen.append(name)
            if index in draft or name not in people:
                assignments[index] = name
    return chosen, assignments


def render_activity(store, agent_id):
    jobs = store.jobs(agent_id, ("done", "failed", "skipped", "queued", "running"), include_deletion=False)
    if not jobs:
        st.caption("No recent activity.")
    for job in jobs:
        result = job["result"] or {}
        label = (f"People folders for {result['preferred']}" if job["item"] == PHOTO_PEOPLE_SYNC
                 else Path(job["item"]).name)
        with st.expander(f"{label} · {job['status'].title()}"):
            if job["item"] != PHOTO_PEOPLE_SYNC:
                st.text(job["item"])
            if job["error"]:
                st.error(job["error"])
            if result.get("tags"):
                st.write("People", ", ".join(result["tags"]))
            if result.get("city"):
                st.write("Location", result["city"])
            if result.get("descriptive_tags"):
                st.write("Descriptive tags", ", ".join(result["descriptive_tags"]))
            if result.get("analysis_error"):
                st.caption(f"Photo suggestions unavailable · {result['analysis_error']}")
            if result.get("location_error"):
                st.caption(f"City lookup unavailable · {result['location_error']}")
            if result.get("face_reference_note"):
                st.caption(result["face_reference_note"])
            if result.get("note"):
                st.write(result["note"])
            for path in result.get("outputs", []):
                st.text(path)
            if job["status"] == "failed" and st.button("Retry", key=f"retry_{job['id']}"):
                store.retry(job["id"])
                st.rerun()


def render_settings(store, agent):
    settings = agent["settings"]
    agent_id = agent["id"]
    recycle_key = f"photo_recycle_{agent_id}"
    confirm_key = f"photo_confirm_recycle_{agent_id}"
    st.text(f"Input folder  {settings['source']}")
    st.text(f"Output folder  {settings['output']}")

    def save_settings(enabled, updated, visual_tags):
        since = settings.get("visual_tags_since")
        if visual_tags and since is None:
            since = time.time()
        store.update_agent(agent_id, enabled, updated | {"visual_tags_since": since if visual_tags else None})

    with st.form(f"settings_{agent['id']}"):
        enabled = st.checkbox("Monitor the input folder", value=bool(agent["enabled"]))
        automatic = st.checkbox(
            "Automatically sort clear matches", value=settings["automatic"],
            help="Photos with unidentified faces go to Review. Turn this off to review every photo before saving.",
        )
        model = st.text_input(
            "Local Ollama vision model", value=settings.get("vision_model", ""),
            help="An installed local vision model can suggest descriptive photo tags.",
        )
        visual_tags = st.checkbox(
            "Generate visual tags for new photos", value=settings.get("visual_tags_since") is not None,
            key=f"photo_visual_tags_{agent_id}",
            help="Use the vision model for photos discovered after enabling this setting. Existing queued photos skip it.",
        )
        recycle = st.checkbox(
            RECYCLE_LABEL, value=settings.get("recycle_originals", False), key=recycle_key, help=RECYCLE_HELP,
        )
        if st.form_submit_button("Save settings"):
            try:
                if visual_tags and not model.strip():
                    raise ValueError("Enter a local Ollama vision model to generate visual tags.")
            except ValueError as error:
                st.error(str(error))
            else:
                updated = settings | {
                    "automatic": automatic, "vision_model": model.strip(),
                    "recycle_originals": recycle,
                }
                updated.pop("categories", None)
                if recycle and not settings.get("recycle_originals"):
                    st.session_state[confirm_key] = (enabled, updated, visual_tags)
                else:
                    save_settings(enabled, updated, visual_tags)
                    st.rerun()

    if confirm_key in st.session_state:
        confirm_recycling(confirm_key, recycle_key, agent_id, "Enable recycling", save_settings)
    render_photo_reset(store, agent)


def cancel_recycling(confirm_key, recycle_key):
    st.session_state.pop(confirm_key, None)
    st.session_state[recycle_key] = False


@st.dialog("Recycle original photos?", dismissible=False)
def confirm_recycling(confirm_key, recycle_key, action_key, label, confirm_action):
    st.warning(
        "The organizer will move originals to the Recycle Bin after it verifies the organized copies "
        "and their tags. OneDrive can sync these removals to other devices."
    )
    confirm, cancel = st.columns(2)
    if confirm.button(label, key=f"enable_recycling_{action_key}", type="primary"):
        try:
            confirm_action(*st.session_state[confirm_key])
        except (OSError, ValueError) as error:
            st.error(str(error))
        else:
            st.session_state.pop(confirm_key, None)
            st.rerun()
    if cancel.button(
        "Cancel", key=f"cancel_recycling_{action_key}", on_click=cancel_recycling, args=(confirm_key, recycle_key),
    ):
        st.rerun()


def render_photo_reset(store, agent):
    agent_id = agent["id"]
    confirmation_key = f"confirm_photo_reset_{agent_id}"
    notice_key = f"photo_reset_notice_{agent_id}"
    notice = st.session_state.pop(notice_key, None)
    if notice is not None:
        st.success("Reset processing history for this input and archive. The next scan will rediscover its photos.")
    if st.button("Reset processing history", key=f"reset_photo_history_{agent_id}"):
        st.session_state[confirmation_key] = True
    if not st.session_state.get(confirmation_key):
        return

    st.warning(
        "This clears this organizer’s jobs and the shared processing history for files in its input folder "
        "and subfolders for this archive. Sorting those photos again can create duplicate copies."
    )
    if agent["settings"].get("recycle_originals"):
        st.caption("Recycling is enabled. The organizer can recycle originals after processing them again.")
    confirm, cancel = st.columns(2)
    if confirm.button("Clear photo history", key=f"clear_photo_history_{agent_id}"):
        cleared = store.reset_jobs(agent_id)
        if cleared is None:
            st.error("This organizer is processing a photo. Wait for it to finish and try again.")
        else:
            st.session_state.pop(confirmation_key, None)
            st.session_state.pop(f"photo_review_drafts_{agent_id}", None)
            st.session_state[notice_key] = cleared
            st.rerun()
    if cancel.button("Cancel reset", key=f"cancel_photo_reset_{agent_id}"):
        st.session_state.pop(confirmation_key, None)
        st.rerun()
