"""Streamlit settings, review, and activity for the document organizer."""

from pathlib import Path

import streamlit as st

from agent_controls import agent_labels, agent_tabs_key, render_delete_agent, select_agent
from document_agent import (
    DEFAULT_CATEGORIES, DOCUMENT_KIND, STARTER_RULES, DocumentHistory, document_settings, plan_move, rules_text,
)


def settings_fields(settings=None):
    current = settings or {
        "categories": DEFAULT_CATEGORIES, "exempt": [], "fallback": "Uncategorized",
        "automatic": True, "model": "",
    }
    categories = st.text_area("Categories", "\n".join(current["categories"]),
                              help="One category per line. Each category gets a destination subfolder.")
    exemptions = st.text_area("Exempt folders", "\n".join(current["exempt"]), placeholder="Templates\nProjects/Active",
                              help="One subfolder per line. Each exemption includes all its descendants.")
    rules = st.text_area("Filing rules", rules_text(current["rules"]) if settings else STARTER_RULES,
                         help="Use filename or text | keyword | category. The first match wins.")
    fallback = st.text_input("Fallback category", current["fallback"],
                             help="Leave blank to review documents with no clear category.")
    model = st.text_input("Local Ollama text model", current["model"],
                          help="Optional. Suggests a category when filing rules do not match.")
    ocr = st.checkbox("Read scanned PDFs with OCR", current.get("ocr", False),
                      help="Uses local English OCR when a PDF has no selectable text.")
    automatic = st.checkbox("Move files automatically", current["automatic"],
                            help="When enabled, eligible documents already in the watched folder can move.")
    return categories, exemptions, rules, fallback, automatic, model, ocr


def render_document_agents(store):
    agents = {agent["id"]: agent for agent in store.agents() if agent["kind"] == DOCUMENT_KIND}
    with st.expander("Create a document organizer", expanded=not agents):
        with st.form("create_document_agent"):
            name = st.text_input("Agent name", value="Document organizer", max_chars=60)
            source = st.text_input("Watched folder")
            output = st.text_input("Organized folder")
            fields = settings_fields()
            if st.form_submit_button("Create document organizer", type="primary"):
                try:
                    if not name.strip():
                        raise ValueError("Enter an agent name.")
                    settings = document_settings(source, output, *fields)
                    agent_id = store.create_agent(DOCUMENT_KIND, name, settings)
                except (OSError, ValueError) as error:
                    st.error(str(error))
                else:
                    st.session_state["selected_document_agent"] = agent_id
                    st.rerun()
    if not agents:
        return
    agent_id = select_agent("Document organizer", agent_labels(agents.values()), "selected_document_agent")
    agent = agents[agent_id]
    if agent["enabled"] and agent["error"]:
        st.error(agent["error"])
    st.button("Refresh document status")
    counts = store.counts(agent_id)
    restored = sum(status == "done" for status in DocumentHistory(store).undo_statuses(agent_id).values())
    for column, label, count in zip(
        st.columns(4),
        ("Queued", "Needs review", "Moved", "Failed"),
        (counts.get("queued", 0) + counts.get("running", 0), counts.get("review", 0),
         counts.get("done", 0) - restored, counts.get("failed", 0)),
    ):
        column.metric(label, count)
    review, activity, settings = st.tabs(
        ("Review", "Activity", "Settings"), key=agent_tabs_key(agent_id), on_change="rerun",
    )
    with review:
        render_review(store, agent)
    with activity:
        render_activity(store, agent_id)
    with settings:
        render_settings(store, agent)
        render_delete_agent(store, agent, "selected_document_agent")


def render_review(store, agent):
    settings = agent["settings"]
    jobs = {job["id"]: job for job in store.jobs(agent["id"], ("review",), oldest_first=True)}
    if not jobs:
        st.caption("No documents are waiting for review.")
        return
    job_id = st.selectbox("Document", list(jobs),
                          format_func=lambda key: str(Path(jobs[key]["item"]).relative_to(settings["source"])),
                          key=f"document_review_{agent['id']}")
    job = jobs[job_id]
    result = job["result"]
    st.text(job["item"])
    st.text(result["reason"])
    names = [None, *settings["categories"]]
    suggestion = result.get("suggestion")
    with st.form(f"document_move_{job_id}"):
        category = st.selectbox("Destination category", names,
                                index=names.index(suggestion) if suggestion in names else 0,
                                format_func=lambda value: value or "Choose a category")
        approve = st.form_submit_button("Move document", type="primary")
        skip = st.form_submit_button("Skip this document")
    if approve:
        try:
            move = plan_move(settings, job, result, category)
        except (OSError, ValueError) as error:
            st.error(str(error))
        else:
            store.transition(job_id, "review", "queued", move)
            st.rerun()
    if skip:
        store.transition(job_id, "review", "skipped", result | {"note": "Skipped in review."})
        st.rerun()


def render_activity(store, agent_id):
    history = DocumentHistory(store)
    undoes = history.undo_statuses(agent_id)
    jobs = store.jobs(agent_id, ("queued", "running", "done", "failed", "skipped"))
    if not jobs:
        st.caption("No recent activity.")
    for job in jobs:
        result = job["result"] or {}
        operation = "Undo · " if result.get("undo") else ""
        st.text(f"{operation}{job['status'].title()} · {Path(job['item']).name}")
        for field in ("destination", "note"):
            if result.get(field):
                st.text(result[field])
        if job["error"]:
            st.text(job["error"])
        if job["status"] == "failed" and st.button("Retry", key=f"retry_document_{job['id']}"):
            store.retry(job["id"])
            st.rerun()
        if job["status"] == "done" and result.get("copied") and not result.get("undo"):
            if job["id"] in undoes:
                st.caption(f"Undo {undoes[job['id']]}.")
            elif st.button("Undo move", key=f"undo_document_{job['id']}"):
                history.request_undo(agent_id, job)
                st.rerun()


def render_settings(store, agent):
    settings = agent["settings"]
    st.text(f"Watched folder · {settings['source']}")
    st.text(f"Organized folder · {settings['output']}")
    with st.form(f"document_settings_{agent['id']}"):
        enabled = st.checkbox("Watch for documents", value=bool(agent["enabled"]))
        fields = settings_fields(settings)
        if st.form_submit_button("Save document settings"):
            try:
                updated = document_settings(settings["source"], settings["output"], *fields)
            except (OSError, ValueError) as error:
                st.error(str(error))
            else:
                store.update_agent(agent["id"], enabled, updated)
                st.rerun()
