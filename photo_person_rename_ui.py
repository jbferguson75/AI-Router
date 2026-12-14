"""Tools controls for a folder-scoped People rename."""

from pathlib import Path

import streamlit as st

from folder_picker import PICKER_KEY, folder_field, render_folder_picker
from photo_person_rename import PersonRename
from tool_progress_ui import render_tool_progress


def render_person_rename(store):
    tool = PersonRename(store)
    latest, counts, failures = tool.status()
    st.header("Rename a person in photos")
    folder_key = "person_rename_folder"
    st.session_state.setdefault(folder_key, latest["result"]["root"] if latest else "")
    folder = folder_field("Folder to update", folder_key,
                          "Select the archive or a year to rename People folders and update photo tags.")
    names = st.columns(2)
    old = names[0].text_input("Current spelling", key="person_rename_old")
    new = names[1].text_input("Corrected name", key="person_rename_new")
    merge = st.checkbox("Merge face references if the corrected name already exists", key="person_rename_merge",
                        help="Use this if both names refer to the same person.")
    start, refresh = st.columns(2)
    if start.button("Rename and update photos", type="primary", key="person_rename_start"):
        try:
            if tool.queue(folder, old, new, merge=merge):
                st.rerun()
            st.info("A People rename is already in progress.")
        except (OSError, RuntimeError, ValueError) as error:
            st.error(str(error))
    refresh.button("Refresh status")
    if (picker := st.session_state.get(PICKER_KEY)) and picker["field"] == folder_key:
        render_folder_picker()
    if not latest:
        return

    result = latest["result"]
    st.text(f"{result['old']} → {result['new']} · {result['root']}")
    render_tool_progress(store, latest["id"], "People rename", group="files")
    st.caption("Future face matches use the corrected name across all photo agents.")
    if latest["status"] == "done":
        pending = counts.get("queued", 0) + counts.get("running", 0)
        st.caption(f"{result['photos']} photos scanned · {counts.get('done', 0)} retagged · "
                   f"{pending} pending · {counts.get('failed', 0)} failed")
        st.caption(f"{result['moves']} People folders updated")
        if result["issues"]:
            with st.expander(f"{result['issues']} entries need attention"):
                for issue in result["examples"]:
                    st.text(issue)
    else:
        st.caption(f"Folder scan {latest['status']}")
        if latest["error"]:
            st.error(latest["error"])
        if latest["status"] == "failed" and st.button("Retry folder scan", key=f"retry_rename_{latest['id']}"):
            store.retry(latest["id"])
            st.rerun()
    for failed in failures:
        st.warning(f"{Path(failed['result']['path']).name} · {failed['error']}")
        if failed["status"] == "failed" and st.button("Retry photo", key=f"retry_rename_{failed['id']}"):
            store.retry(failed["id"])
            st.rerun()
