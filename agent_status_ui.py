"""Status and controls for all local agents."""

import streamlit as st

from agent_controls import agent_labels, agent_tabs_key, render_delete_agent


AGENT_PAGES = {
    "photo": ("Photos", "selected_agent"),
    "mail": ("Email", "selected_mail_agent"),
    "document": ("Documents", "selected_document_agent"),
    "daily": ("Daily planner", "selected_daily_planner"),
}


def open_settings(agent_id, agent_type, selection_key):
    st.session_state["main_page"] = "Agents"
    st.session_state["agent_type"] = agent_type
    st.session_state[selection_key] = agent_id
    st.session_state[agent_tabs_key(agent_id)] = "Settings"


def render_agent_status(store):
    st.title("Agent Status")
    st.button("Refresh status")
    worker_online = store.worker_running()
    if worker_online is None:
        st.warning("Worker status is unavailable.")
    elif worker_online:
        st.caption("Agent worker is running.")
    else:
        st.warning("Agent worker is offline. Enabled agents will resume when the worker starts.")

    agents = store.agent_statuses()
    if not agents:
        st.info("No agents have been created yet.")
        return

    st.caption("Stopping an agent pauses new jobs. Jobs already in progress can finish.")
    for kind, (agent_type, selection_key) in AGENT_PAGES.items():
        group = [agent for agent in agents if agent["kind"] == kind]
        labels = agent_labels(group)
        for agent in group:
            if worker_online and agent["running"]:
                state = "Processing" if agent["enabled"] else "Finishing current job"
            else:
                state = "Enabled" if agent["enabled"] else "Paused"

            agent_id = agent["id"]
            with st.container(border=True):
                st.text(labels[agent_id])
                st.caption(f"{agent_type} · {state}")
                st.text(f"{agent['queued']} queued · {agent['review']} awaiting review · {agent['failed']} failed")
                if agent["error"]:
                    st.error(agent["error"])
                if agent["job_error"] and agent["job_error"] != agent["error"]:
                    st.error(f"Latest job error · {agent['job_error']}")
                if not (agent["error"] or agent["job_error"] or agent["failed"]):
                    st.caption("No errors")

                toggle, settings, delete = st.columns(3)
                toggle.button(
                    "Stop agent" if agent["enabled"] else "Start agent", key=f"toggle_agent_{agent_id}",
                    on_click=store.set_enabled, args=(agent_id, not agent["enabled"]),
                )
                settings.button(
                    "Settings", key=f"open_agent_settings_{agent_id}", on_click=open_settings,
                    args=(agent_id, agent_type, selection_key),
                )
                render_delete_agent(store, agent, selection_key, labels[agent_id], button_container=delete)
