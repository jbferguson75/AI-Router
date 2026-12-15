"""Preview and restore retained photo processing history."""

from pathlib import Path

import streamlit as st

from folder_picker import PICKER_KEY, folder_field, render_folder_picker
from photo_history_import import PhotoHistoryImport
from tool_progress_ui import render_tool_progress


def render_photo_history_import(store):
    tool = PhotoHistoryImport(store)
    latest = tool.latest()
    result = latest["result"] if latest else {}
    st.header("Rebuild photo processing history")
    source_key, archive_key = "photo_history_source", "photo_history_archive"
    st.session_state.setdefault(source_key, result.get("source", ""))
    st.session_state.setdefault(archive_key, result.get("archive", ""))
    source = folder_field("Originals folder", source_key, "Choose the input folder or one of its year folders.")
    archive = folder_field("Organized archive", archive_key, "Use the output folder the new photo agent will use.")
    year = st.text_input("Archive year (optional)", value=result.get("year") or "", max_chars=4,
                         help="Pair a source year folder with the corresponding archive year when filenames repeat.")
    go, refresh = st.columns(2)
    if go.button("Preview filename matches", key="photo_history_preview", type="primary"):
        try:
            if tool.queue(source, archive, year.strip() or None):
                st.rerun()
            st.info("A photo history rebuild is already running.")
        except (OSError, RuntimeError, ValueError) as error:
            st.error(str(error))
    refresh.button("Refresh status", key="photo_history_refresh")
    if (picker := st.session_state.get(PICKER_KEY)) and picker["field"] in {source_key, archive_key}:
        render_folder_picker()
    if not latest:
        return

    st.text(f"{result['source']} → {result['archive']}")
    if result["year"]:
        st.caption(f"Archive year {result['year']}")
    label = "Filename preview" if result["phase"] == "preview" else "Photo history rebuild"
    render_tool_progress(store, latest["id"], label, rendered_status=latest["status"])
    if latest["status"] == "failed":
        st.error(latest["error"])
        if st.button("Retry history rebuild", key="photo_history_retry"):
            store.retry(latest["id"])
            st.rerun()
        return
    if latest["status"] != "done":
        return
    if result["phase"] == "done":
        st.success(f"Added {result['imported']} files to processing history.")
        if result["changed"]:
            st.warning(f"{result['changed']} matches changed after preview and were skipped.")
        return

    st.caption(f"{result['matched']} matches · {result['already']} already recorded · "
               f"{result['ambiguous']} ambiguous · {result['unmatched']} unmatched")
    if result["issues"]:
        with st.expander(f"{result['issues']} entries could not be checked"):
            for issue in result["examples"]:
                st.text(issue)
    if not result["matched"]:
        return
    st.caption("Matches use filenames and file properties. Review the preview before saving.")
    if st.button("Save matched history", key="photo_history_apply", type="primary"):
        if tool.approve(latest["id"]):
            st.rerun()
        st.warning("A newer preview may be available. Refresh status before applying.")
    st.dataframe([{"Original": str(Path(match["source"]).relative_to(result["source"])),
                   "Organized file": str(Path(match["destination"]).relative_to(result["archive"]))}
                  for match in tool.matches(latest["id"])], hide_index=True)
    if result["matched"] > 50:
        st.caption("Showing the first 50 matches.")
