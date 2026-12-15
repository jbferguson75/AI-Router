"""Settings controls shared by local agents."""

import streamlit as st


def agent_labels(agents):
    labels = {agent["id"]: agent["name"] for agent in agents}
    # Streamlit uses the displayed label to identify the selected option.
    if len(set(labels.values())) < len(labels):
        return {key: f"{number}. {name}" for number, (key, name) in enumerate(labels.items(), start=1)}
    return labels


def select_agent(label, options, key):
    if key in st.session_state and st.session_state[key] not in options:
        st.session_state.pop(key)
    return st.selectbox(label, list(options), format_func=options.get, key=key)


def agent_tabs_key(agent_id):
    return f"agent_tabs_{agent_id}"


def render_delete_agent(store, agent, selection_key, label=None, *, button_container=None):
    agent_id = agent["id"]
    confirmation_key = f"confirm_delete_agent_{agent_id}"
    controls = st if button_container is None else button_container
    if controls.button("Delete agent", key=f"delete_agent_{agent_id}"):
        st.session_state[confirmation_key] = True
    if not st.session_state.get(confirmation_key):
        return

    name = label or agent["name"]
    st.text(f"Delete {name}?")
    if agent["kind"] == "photo":
        st.warning("This removes the organizer, its settings, and its job queue. "
                   "Completed photo and video history stays available to organizers using the same archive.")
    else:
        st.warning("This permanently removes the agent, its settings, and its processing history. "
                   "Existing files and mailbox contents stay where they are.")
    extra = {
        "photo": "All photo agents share the saved people, face references, and GPS places.",
        "mail": "This also removes its locally saved mailbox connection.",
        "daily": "This also removes its saved checklist progress.",
    }.get(agent["kind"])
    if extra:
        st.caption(extra)

    confirm, cancel = st.columns(2)
    if confirm.button("Permanently delete agent", key=f"confirm_delete_{agent_id}"):
        if not store.delete_agent(agent_id):
            st.error("This agent has a job in progress. Pause it in Settings and try again when the job finishes.")
        else:
            st.session_state.pop(confirmation_key, None)
            if st.session_state.get(selection_key) == agent_id:
                st.session_state.pop(selection_key, None)
            st.session_state["deleted_agent_notice"] = f"Deleted {name}."
            st.rerun()
    if cancel.button("Cancel deletion", key=f"cancel_delete_{agent_id}"):
        st.session_state.pop(confirmation_key, None)
        st.rerun()
