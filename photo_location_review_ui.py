"""Streamlit controls for one-off photo location reviews."""

from pathlib import Path

import streamlit as st

from folder_picker import PICKER_KEY, folder_field, render_folder_picker
from photo_deletion_ui import display_path, render_candidate
from photo_location_review import REVIEWED, PhotoLocationReview, pending_location
from tool_progress_ui import render_tool_progress


def render_location_tool(store):
    review = PhotoLocationReview(store)
    scans = review.latest_scans()
    st.header("Photo location review")
    if queued := st.session_state.pop("location_tool_bulk_queued", None):
        st.success(f"Queued the correction for {queued} {'photo' if queued == 1 else 'photos'}.")
    st.caption("Review unknown and custom locations in a folder and all its subfolders.")
    folder_key = "location_tool_folder"
    results_key = "location_tool_results"
    st.session_state.setdefault(folder_key, next(iter(scans), ""))
    folder = folder_field("Folder to scan", folder_key, "Choose a folder on the AI Router computer.")
    controls, refresh = st.columns(2)
    if controls.button("Scan locations", type="primary"):
        try:
            if root := review.queue_folder(folder):
                st.session_state[results_key] = root
                st.rerun()
            st.info("A location scan is already in progress.")
        except (OSError, ValueError, RuntimeError) as error:
            st.error(str(error))
    refresh.button("Refresh status")
    if (picker := st.session_state.get(PICKER_KEY)) and picker["field"] == folder_key:
        render_folder_picker()
    if not scans:
        return
    selected = st.selectbox("Results for folder", list(scans), key=results_key)
    scan = scans[selected]
    render_tool_progress(store, scan["id"], "Location corrections" if scan["status"] == "done" else "Location scan",
                         group="location")
    if scan["status"] != "done":
        if scan["error"]:
            st.error(scan["error"])
        if scan["status"] == "failed" and st.button("Retry location scan", key=f"retry_location_scan_{scan['id']}"):
            store.retry(scan["id"])
            st.rerun()
        return

    result = scan["result"]
    st.caption(f"{result['total']} photos checked · {result['candidates']} flagged for location review")
    if result["unreadable"]:
        with st.expander(f"{result['unreadable']} read errors"):
            for error in result["examples"]:
                st.text(error)
    corrections = review.corrections(scan["id"])
    if corrections:
        counts = review.correction_counts(scan["id"])
        outstanding = counts.get("queued", 0) + counts.get("running", 0)
        failed = counts.get("failed", 0)
        with st.expander("Saved corrections", expanded=bool(outstanding or failed)):
            st.caption(f"{counts.get(REVIEWED, 0)} updated · {outstanding} pending · {failed} failed")
            for correction in corrections:
                saved = correction["result"]
                status = correction["status"]
                if status == REVIEWED:
                    st.caption(f"Updated photo · {saved['destination']}")
                else:
                    st.caption(f"{Path(saved['path']).name} · {status.title()}")
                if correction["error"]:
                    st.warning(correction["error"])
                if status == "failed" and st.button("Retry correction", key=f"retry_location_{correction['id']}"):
                    store.retry(correction["id"])
                    st.rerun()
    jobs, places = review.pending(scan["id"])
    if not jobs:
        st.info("No photos awaiting location review.")
        return
    by_id = {job["id"]: job for job in jobs}
    root = Path(selected)
    selection_key = f"location_tool_photo_{scan['id']}"
    if st.session_state.get(selection_key) not in by_id:
        st.session_state.pop(selection_key, None)
    choice = st.selectbox("Photo to review", list(by_id), key=selection_key,
                          format_func=lambda job_id: display_path(root, by_id[job_id]["result"]["path"]))
    job = by_id[choice]
    candidate = job["result"]
    visible = render_candidate(root, candidate, "Photo")
    expected = pending_location(candidate, places)
    default, anchor = expected
    if coordinates := candidate["coordinates"]:
        st.caption(f"GPS {coordinates[0]:.6f}, {coordinates[1]:.6f}")
    elif anchor is None:
        st.caption("Without GPS, a name is saved for this photo only.")
    if anchor is not None:
        st.caption("Changing this name updates the shared custom location.")

    value = st.text_input("Location", value=default or "", placeholder="City, state or country",
                          key=f"location_tool_name_{choice}_{hash(default)}")
    apply_to_matches = False
    if anchor is not None:
        apply_to_matches = st.checkbox(
            "Apply to all unreviewed photos at this custom location", key=f"bulk_location_{choice}",
            help="Save correction also updates matching photos in this folder scan’s review queue.",
        )
    confirm, modify = st.columns(2)
    confirmed = confirm.button("Confirm location" if default else "Confirm unknown", disabled=not visible,
                               key=f"confirm_location_{choice}")
    changed = modify.button("Save correction", type="primary", disabled=not visible, key=f"save_location_{choice}")
    if confirmed or changed:
        try:
            bulk = changed and apply_to_matches
            count = review.decide(job, expected, value, modified=changed, apply_to_matches=bulk)
            if not count:
                st.warning("This review or location changed in another session. Refresh and review it again.")
            else:
                if bulk:
                    st.session_state["location_tool_bulk_queued"] = count
                st.rerun()
        except (OSError, ValueError, RuntimeError) as error:
            st.error(str(error))
