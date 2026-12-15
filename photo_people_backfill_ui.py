"""Folder preview and missing-date review for a People backfill."""

from datetime import date
from pathlib import Path

import streamlit as st

from folder_picker import PICKER_KEY, folder_field, render_folder_picker
from media_dates import file_modified_date
from photo_deletion_ui import display_path, render_candidate
from photo_people_backfill import PeopleBackfill, READY, REVIEW, SKIPPED
from tool_progress_ui import render_tool_progress


def render_people_backfill(store):
    tool = PeopleBackfill(store)
    scan = tool.latest()
    st.header("Backfill People names by date")
    people = {key: person["name"] for key, person in tool.gallery.person_details().items() if person["name_dates"]}
    if not people:
        st.info("Add a dated name change in Agents → Photos → People to use this tool.")
        return
    person = st.selectbox("Person", list(people), format_func=people.__getitem__, key="people_backfill_person")
    folder_key = "people_backfill_folder"
    st.session_state.setdefault(folder_key, scan["result"]["root"] if scan else "")
    folder = folder_field("Folder to preview", folder_key, "Select the organized archive or a folder within it.")
    start, refresh = st.columns(2)
    if start.button("Preview changes", type="primary", key="people_backfill_preview"):
        try:
            if tool.queue(folder, person):
                st.rerun()
            st.info("A People backfill is already running.")
        except (OSError, ValueError, RuntimeError) as error:
            st.error(str(error))
    refresh.button("Refresh status", key="people_backfill_refresh")
    if (picker := st.session_state.get(PICKER_KEY)) and picker["field"] == folder_key:
        render_folder_picker()
    if scan is None:
        return
    result = scan["result"]
    root, run = Path(result["root"]), scan["id"]
    st.text(f"{result['person']['name']} · {root}")
    render_tool_progress(store, run, "People backfill", group="files")
    if scan["status"] != "done":
        st.caption(f"Preview {scan['status']}")
        if scan["error"]:
            st.error(scan["error"])
        if scan["status"] == "failed" and st.button("Retry preview", key=f"retry_backfill_preview_{run}"):
            store.retry(run)
            st.rerun()
        return

    counts = tool.counts(run)
    pending, ready = counts.get(REVIEW, 0), counts.get(READY, 0)
    active = counts.get("queued", 0) + counts.get("running", 0)
    st.caption(f"{result['scanned']} photos scanned · {ready} ready · {pending} missing dates · "
               f"{counts.get(SKIPPED, 0)} skipped or already correct")
    if result["issues"]:
        with st.expander(f"{result['issues']} entries could not be previewed"):
            for issue in result["examples"]:
                st.text(issue)
    if pending:
        review_missing_date(tool, scan, root)
    if ready:
        st.subheader("Proposed changes")
        page_size = 50
        pages = (ready + page_size - 1) // page_size
        page = st.number_input("Preview page", min_value=1, max_value=pages, key=f"people_backfill_page_{run}") if pages > 1 else 1
        jobs = tool.photos(run, READY, offset=(page - 1) * page_size, limit=page_size)
        st.dataframe([preview_row(root, job["result"]) for job in jobs], hide_index=True)
        if pending:
            st.caption("Review or skip the photos with missing capture dates before applying.")
        if st.button("Apply previewed changes", type="primary", disabled=bool(pending or active), key="people_backfill_apply"):
            try:
                tool.approve(scan)
                st.rerun()
            except ValueError as error:
                st.error(str(error))
    if active or counts.get("done") or counts.get("failed"):
        st.caption(f"{counts.get('done', 0)} photos updated · {active} pending · {counts.get('failed', 0)} failed")
        for failed in tool.photos(run, "failed", limit=15):
            st.warning(f"{display_path(root, failed['result']['path'])} · {failed['error']}")
            if st.button("Retry photo", key=f"retry_people_backfill_{failed['id']}"):
                store.retry(failed["id"])
                st.rerun()


def review_missing_date(tool, scan, root):
    st.subheader("Photos without a capture date")
    jobs = {job["id"]: job for job in tool.photos(scan["id"], REVIEW)}
    if not jobs:
        st.rerun()
    key = f"people_backfill_missing_{scan['id']}"
    if st.session_state.get(key) not in jobs:
        st.session_state.pop(key, None)
    choice = st.selectbox("Photo to review", list(jobs), key=key,
                          format_func=lambda value: display_path(root, jobs[value]["result"]["path"]))
    job = jobs[choice]
    visible = render_candidate(root, job["result"], "Photo with missing capture date")
    st.text(f"Current person tags · {', '.join(job['result']['before']) or 'None'}")
    suggested_date = None
    if visible:
        try:
            suggested_date = file_modified_date(Path(job["result"]["path"]).stat())
        except (OSError, OverflowError, ValueError):
            pass
    capture = st.date_input("Date this photo was taken", value=suggested_date, min_value=date.min, max_value=date.max,
                            key=f"people_backfill_date_{choice}",
                            help="The suggested date comes from the photo’s Date modified. You can change it before confirming.")
    if capture:
        preferred, aliases = tool.gallery.names_for_date(scan["result"]["person"], capture.isoformat())
        st.caption(f"Proposed person tags · {', '.join([preferred, *aliases])}")
    confirm, omit = st.columns(2)
    use = confirm.button("Use this date", disabled=not visible, key=f"people_backfill_use_{choice}")
    skip = omit.button("Skip this photo", key=f"people_backfill_skip_{choice}")
    if use and capture is None:
        st.error("Enter the date the photo was taken.")
    elif use or skip:
        try:
            tool.review(scan, job, capture if use else None)
            st.rerun()
        except (OSError, RuntimeError, ValueError, SyntaxError) as error:
            st.error(str(error))


def preview_row(root, result):
    def label(value):
        path = Path(value)
        return str(path.relative_to(root)) if path.is_relative_to(root) else str(path)

    changes = []
    for move in result["moves"]:
        destination = label(move["destination"])
        previous = label(move["path"]) if "path" in move else "Add"
        changes.append(f"{previous} → {destination}")
    return {
        "Photo": display_path(root, result["path"]),
        "Capture date": result["capture_date"],
        "Current person tags": ", ".join(result["before"]),
        "Proposed person tags": ", ".join(result["after"]),
        "People entries": "\n".join(changes) or "Already in the correct folder",
    }
