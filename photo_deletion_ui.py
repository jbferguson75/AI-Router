"""One-off photo scans and individual recycle decisions in Tools."""

from io import BytesIO
from pathlib import Path

import streamlit as st

from agent_store import TOOL_QUEUE_ID
from folder_picker import PICKER_KEY, folder_field, render_folder_picker
from photo_deletion import PhotoDeletionReview, RECYCLED, REVIEW, preview_photo
from photo_faces import open_photo
from tool_progress_ui import render_tool_progress


def render_deletion_tool(store):
    review = PhotoDeletionReview(store)
    folders = review.folders()
    st.header("Photo deletion review")
    st.caption("Scan a folder and all its subfolders for duplicates, technical problems, and temporary photos.")
    folder_key = "deletion_scan_folder"
    results_key = "deletion_results_folder"
    st.session_state.setdefault(folder_key, folders[0] if folders else "")
    folder = folder_field("Folder to scan", folder_key, "Choose a folder on the AI Router computer.")
    latest = review.jobs(TOOL_QUEUE_ID, ("queued", "running", "done", "failed"), action="scan", limit=1)
    model = st.text_input(
        "Vision model", value=latest[0]["result"]["model"] if latest else "", key="deletion_tool_model",
        help="Enter a local Ollama vision model for image quality and temporary photo checks. "
             "Leave blank to look for duplicates only.",
    )
    recheck = st.checkbox("Recheck kept photos", key="deletion_tool_recheck")
    start, refresh = st.columns(2)
    if start.button("Scan for deletion proposals", type="primary"):
        try:
            if review.queue_folder(folder, model.strip(), recheck):
                st.session_state[results_key] = review.folders()[0]
                st.rerun()
            st.info("A deletion review scan is already in progress.")
        except (OSError, RuntimeError, ValueError) as error:
            st.error(str(error))
    refresh.button("Refresh status")
    if (picker := st.session_state.get(PICKER_KEY)) and picker["field"] == folder_key:
        render_folder_picker()

    if folders:
        scope = st.selectbox("Results for folder", folders, key=results_key)
        render_deletion_review(review, TOOL_QUEUE_ID, Path(scope), scope=scope)
    if legacy := review.legacy_agents():
        previous = st.expander("Earlier photo organizer reviews", on_change="rerun")
        with previous:
            if previous.open:
                agent_id = st.selectbox("Photo organizer", list(legacy), format_func=legacy.__getitem__,
                                        key="legacy_deletion_agent")
                render_deletion_review(review, agent_id, Path(store.get_agent(agent_id)["settings"]["output"]))


def render_deletion_review(review, agent_id, root, *, scope=None):
    latest = review.jobs(agent_id, ("queued", "running", "done", "failed"), action="scan", limit=1, root=scope)
    render_deletion_activity(review, agent_id, latest, scope=scope)
    jobs = review.jobs(agent_id, (REVIEW,), root=scope)
    if not jobs:
        st.caption("No photos awaiting a deletion decision.")
        return

    by_id = {job["id"]: job for job in jobs}
    selection_key = f"deletion_photo_{agent_id}"
    if st.session_state.get(selection_key) not in by_id:
        st.session_state.pop(selection_key, None)
    choice = st.selectbox("Photo proposed for deletion", list(by_id), key=selection_key,
                          format_func=lambda job_id: display_path(root, by_id[job_id]["result"]["path"]))
    result = by_id[choice]["result"]
    st.text(result["reason"])
    comparison = result.get("comparison")
    if comparison:
        candidate_column, reference_column = st.columns(2)
        with candidate_column:
            visible = render_candidate(root, result, "Proposed photo")
        with reference_column:
            render_candidate(root, comparison, "Comparison photo")
    else:
        visible = render_candidate(root, result, "Proposed photo")

    keep, recycle = st.columns(2)
    confirm_key = f"deletion_confirm_{agent_id}"
    selection = (choice, result["scan"])
    widget_id = "_".join(selection)
    if keep.button("Keep", key=f"deletion_keep_{widget_id}", disabled=not visible):
        review.decide(agent_id, *selection, recycle=False)
        st.session_state.pop(confirm_key, None)
        st.rerun()
    if recycle.button("Recycle", key=f"deletion_recycle_{widget_id}", disabled=not visible):
        st.session_state[confirm_key] = selection
    if visible and st.session_state.get(confirm_key) == selection:
        st.warning("Move this photo to the Recycle Bin? Any verified People links for an organized photo "
                   "will also be recycled.")
        confirm, cancel = st.columns(2)
        if confirm.button("Send to Recycle Bin", key=f"deletion_confirm_recycle_{widget_id}", type="primary"):
            review.decide(agent_id, *selection, recycle=True)
            st.session_state.pop(confirm_key, None)
            st.rerun()
        if cancel.button("Cancel", key=f"deletion_cancel_{widget_id}"):
            st.session_state.pop(confirm_key, None)
            st.rerun()


def display_path(root, value):
    path = Path(value)
    return str(path.relative_to(root)) if path.is_relative_to(root) else path.name


def render_candidate(root, candidate, label):
    try:
        image = open_photo(preview_photo(root, candidate))
    except (OSError, ValueError) as error:
        st.caption(f"{label} unavailable · {error}")
        return False
    image.thumbnail((700, 480))
    preview = BytesIO()
    image.save(preview, "JPEG")
    st.image(preview.getvalue(), caption=f"{label} · {display_path(root, candidate['path'])}", width="content")
    return True


def render_deletion_activity(review, agent_id, latest, *, scope):
    if latest:
        scan = latest[0]
        render_tool_progress(review.store, scan["id"], "Deletion screening" if scan["status"] == "done" else "Photo scan",
                             group="deletion")
        result = scan["result"]
        label = scope or result["year"] or "Whole destination"
        if scan["status"] == "done":
            st.caption(f"{label} · {result['total']} photos indexed · {result['proposed']} duplicate proposals · "
                       f"{result['scheduled']} queued for model review")
            if result["unreadable"]:
                with st.expander(f"{result['unreadable']} read errors"):
                    for error in result["examples"]:
                        st.text(error)
        else:
            if scan["error"]:
                st.error(scan["error"])
            if scan["status"] == "failed" and st.button("Retry scan", key=f"deletion_retry_scan_{scan['id']}"):
                review.store.retry(scan["id"])
                st.rerun()
    screening = review.jobs(agent_id, ("queued", "running"), action="screen", limit=1, root=scope)
    if screening:
        st.caption("Photo screening is in progress. Use Refresh status for new proposals.")
    errors = review.jobs(agent_id, ("failed",), action="screen", limit=1, root=scope)
    if errors:
        st.warning(f"Some photos could not be screened · {errors[0]['error']}. You can run the scan again.")
    actions = review.jobs(agent_id, ("queued", "running", "failed", RECYCLED), action="recycle", limit=12, root=scope)
    if actions:
        with st.expander("Recycle activity", expanded=any(job["status"] == "failed" for job in actions)):
            for job in actions:
                name = Path(job["result"]["path"]).name
                status = "Recycled" if job["status"] == RECYCLED else job["status"].title()
                st.write(f"{name} · {status}")
                if job["error"]:
                    st.error(job["error"])
                if job["status"] == "failed" and st.button("Retry recycle", key=f"deletion_retry_{job['id']}"):
                    review.store.retry(job["id"])
                    st.rerun()
