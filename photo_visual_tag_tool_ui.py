"""Controls and progress for on-demand photo tagging."""

from pathlib import Path

import streamlit as st

from folder_picker import PICKER_KEY, folder_field, render_folder_picker
from photo_visual_tag_tool import VisualTagTool
from tool_progress_ui import render_tool_progress


def render_visual_tag_tool(store):
    tool = VisualTagTool(store)
    latest = tool.latest()
    result = latest["result"] if latest else {}
    st.header("Generate photo tags")
    st.caption("Add descriptive tags to JPEG, PNG, TIFF, and WebP photos in a folder and its subfolders.")
    folder_key = "visual_tag_folder"
    st.session_state.setdefault(folder_key, result.get("root", ""))
    folder = folder_field("Folder to tag", folder_key, "For an organized archive, tags are added to the Locations photos.")
    model = st.text_input("Vision model", value=result.get("model", ""), placeholder="gemma3:latest",
                          key="visual_tag_model", help="Enter the name of a local Ollama vision model.")
    recheck = st.checkbox("Recheck photos already processed by this model", key="visual_tag_recheck")
    start, refresh = st.columns(2)
    if start.button("Generate tags", key="visual_tag_start", type="primary"):
        try:
            if tool.queue(folder, model, recheck=recheck):
                st.rerun()
            st.info("A visual tagging run is already in progress.")
        except (OSError, RuntimeError, ValueError) as error:
            st.error(str(error))
    refresh.button("Refresh status", key="visual_tag_refresh")
    if (picker := st.session_state.get(PICKER_KEY)) and picker["field"] == folder_key:
        render_folder_picker()
    if not latest:
        return
    st.text(f"{result['root']} · {result['model']}")
    render_tool_progress(store, latest["id"], "Visual tagging", group="files")
    if latest["status"] == "failed":
        st.error(latest["error"])
        if st.button("Retry folder scan", key="visual_tag_retry_scan"):
            store.retry(latest["id"])
            st.rerun()
    if latest["status"] == "done":
        if not result["total"]:
            st.info("No supported photos were found in this folder.")
        if result["issues"]:
            with st.expander(f"{result['issues']} folder read errors"):
                for issue in result["examples"]:
                    st.text(issue)
        for job in tool.issues(latest["id"]):
            details = job["error"] or job["result"]["note"]
            st.warning(f"{Path(job['result']['path']).name} · {details}")
            if job["status"] == "failed" and st.button("Retry photo", key=f"visual_tag_retry_{job['id']}"):
                store.retry(job["id"])
                st.rerun()
