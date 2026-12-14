"""Tools page for rebuilding shortcuts on the AI Router computer."""

import os

import streamlit as st

from folder_picker import PICKER_KEY, folder_field, render_folder_picker
from rebuild_people_shortcuts import latest_rebuild, queue_rebuild, summary
from tool_progress_ui import render_tool_progress


def render_shortcut_rebuild(store):
    st.header("Rebuild People shortcuts")
    st.caption("Create relative Windows shortcuts in People folders on the computer running AI Router.")
    if os.name != "nt":
        st.info("Run this tool on the Windows computer that needs the shortcuts.")
        return
    latest = latest_rebuild(store)
    folder_key = "shortcut_rebuild_folder"
    st.session_state.setdefault(folder_key, latest["result"]["root"] if latest else "")
    folder = folder_field("Photo archive or year folder", folder_key,
                          "Choose the local folder containing your synced photo archive.")
    actions, refresh = st.columns(2)
    if actions.button("Rebuild shortcuts", type="primary", key="rebuild_people_shortcuts"):
        try:
            if queue_rebuild(store, folder):
                st.rerun()
            st.info("A shortcut rebuild is already in progress.")
        except (OSError, RuntimeError, ValueError) as error:
            st.error(str(error))
    refresh.button("Refresh status")
    if (picker := st.session_state.get(PICKER_KEY)) and picker["field"] == folder_key:
        render_folder_picker()
    if latest:
        result = latest["result"]
        st.text(result["root"])
        render_tool_progress(store, latest["id"], "Shortcut rebuild")
        if latest["status"] == "done":
            st.success(summary(result))
            if result["issues"]:
                with st.expander(f"{result['issues']} entries could not be checked or rebuilt"):
                    for example in result["examples"]:
                        st.text(example)
        else:
            if latest["error"]:
                st.error(latest["error"])
            if latest["status"] == "failed" and st.button("Retry rebuild", key=f"retry_shortcut_rebuild_{latest['id']}"):
                store.retry(latest["id"])
                st.rerun()
