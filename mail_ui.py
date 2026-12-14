"""Streamlit inbox review and rule settings."""

from urllib.parse import urlsplit

import streamlit as st

from agent_controls import agent_labels, agent_tabs_key, render_delete_agent, select_agent
from email_agent import approve_action, mail_settings, parse_rules, rules_text
from mail_state import MAIL_KIND, MailState


PROVIDERS = {"Outlook.com": "outlook", "Gmail": "gmail", "IMAP": "imap"}
MAIL_ACTIONS = {
    "keep": "Keep in Inbox",
    "archive": "Archive",
    "file": "Move to folder or label",
    "save": "File in the saved folder or label",
    "export": "Save a local .eml copy",
    "trash": "Move to Trash or Deleted Items",
}
PROVIDER_HOSTS = {
    "outlook": {"outlook.live.com", "outlook.office.com", "outlook.office365.com"},
    "gmail": {"mail.google.com"},
}
CONNECT_ARGS = {
    "outlook": "--outlook-client-id YOUR_CLIENT_ID",
    "gmail": '--gmail-client-json "PATH_TO_DESKTOP_CLIENT_JSON"',
    "imap": '--imap-host imap.example.com --imap-user "YOU@example.com"',
}


def mailbox_url(provider, value):
    try:
        parsed = urlsplit(value)
        if (parsed.scheme == "https" and parsed.hostname in PROVIDER_HOSTS.get(provider, ())
                and parsed.port in {None, 443} and not parsed.username and not parsed.password):
            return value
    except ValueError:
        pass
    return ""


def render_mail_agents(store):
    state = MailState(store)
    agents = {agent["id"]: agent for agent in store.agents() if agent["kind"] == MAIL_KIND}
    with st.expander("Create an email organizer", expanded=not agents):
        with st.form("create_mail_agent"):
            name = st.text_input("Agent name", value="Email organizer", max_chars=60)
            provider = st.selectbox("Mailbox provider", list(PROVIDERS))
            days = st.number_input("Days of existing inbox mail to review", 0, 365, value=14)
            if st.form_submit_button("Create email organizer", type="primary"):
                try:
                    settings = mail_settings(PROVIDERS[provider], days)
                    agent_id = store.create_agent(MAIL_KIND, name, settings)
                except ValueError as error:
                    st.error(str(error))
                else:
                    st.session_state["selected_mail_agent"] = agent_id
                    st.rerun()
    if not agents:
        return
    addresses = state.addresses()
    agent_names = agent_labels(agents.values())
    labels = {
        key: f"{agent_names[key]} · {addresses.get(key) or (agent['settings']['provider'] + ' ' + key[:6])}"
        for key, agent in agents.items()
    }
    agent_id = select_agent("Email organizer", labels, "selected_mail_agent")
    agent = agents[agent_id]
    provider = agent["settings"]["provider"]
    args = CONNECT_ARGS[provider]
    command = f".\\.venv\\Scripts\\python.exe .\\mail_oauth.py {agent_id} {args}"
    address = addresses.get(agent_id)
    if address is None:
        if provider == "imap":
            st.info("Run the connection command on the computer hosting AI Router. It prompts for your IMAP app password.")
        else:
            st.info("Connect the mailbox on the computer running AI Router. Consent opens in its local browser.")
        st.code(command, language="powershell")
        if provider != "imap":
            st.caption("Add --include-calendar to also connect your primary calendar.")
        st.button("Refresh mailbox connection")
    else:
        st.text(f"Connected mailbox · {address}")
        if provider != "imap" and agent_id not in state.calendar_addresses():
            with st.expander("Connect calendar access"):
                st.caption("Reconnect this account to include its primary calendar in the daily planner.")
                st.code(command + " --include-calendar", language="powershell")
        if agent["enabled"] and agent["error"]:
            st.error(agent["error"])
    st.button("Refresh email status")
    tabs = st.tabs(
        ("Action needed", "Review", "Unsubscribe", "Activity", "Settings"),
        key=agent_tabs_key(agent_id), on_change="rerun",
    )
    for tab, view in zip(tabs[:3], ("action", "all", "unsubscribe")):
        with tab:
            render_mail_review(store, state, agent, view)
    with tabs[3]:
        render_mail_activity(store, agent)
    with tabs[4]:
        render_mail_settings(store, agent)
        render_delete_agent(store, agent, "selected_mail_agent", labels[agent_id])


def render_mail_review(store, state, agent, view):
    jobs = state.review(agent["id"], view)
    if not jobs:
        st.caption("No messages waiting in this view.")
        return
    if view == "unsubscribe":
        groups = {}
        for job in jobs:
            groups.setdefault(job["result"]["list_id"], []).append(job)
        group = st.selectbox(
            "Mailing list", list(groups),
            format_func=lambda key: f"{key} ({len(groups[key])} shown)",
            key=f"mail_list_{agent['id']}",
        )
        jobs = groups[group]
    options = {job["id"]: job for job in jobs}
    job_id = st.selectbox(
        "Message", list(options), format_func=lambda key: options[key]["result"]["subject"],
        key=f"mail_message_{agent['id']}_{view}",
    )
    result = options[job_id]["result"]
    st.text(result["subject"])
    for field in ("sender", "date", "reason", "action", "deadline", "evidence", "rule"):
        if result.get(field):
            st.text(f"{field.replace('_', ' ').capitalize()} · {result[field]}")
    if result.get("model_error"):
        st.caption("The local model could not classify this message. Review it before filing.")
    url = mailbox_url(agent["settings"]["provider"], result.get("url", ""))
    if url:
        title = "Open message to unsubscribe in your mailbox" if view == "unsubscribe" else "Open original in mailbox"
        st.link_button(title, url)
    if view == "unsubscribe":
        if not url:
            st.caption("Open this message in your mail client to review the unsubscribe option.")
        if st.button("Mark this mailing list reviewed", key=f"finish_unsub_{job_id}"):
            state.finish_unsubscribe(agent["id"], result["list_id"])
            st.rerun()
        return

    actions = list(MAIL_ACTIONS)
    suggestion = result["suggestion"] if result["suggestion"] in actions else "keep"
    operation = st.selectbox(
        "Action", actions, index=actions.index(suggestion), format_func=MAIL_ACTIONS.get,
        key=f"mail_action_{job_id}_{view}",
    )
    destination = ""
    if operation == "file":
        destination = st.text_input("Folder or label", value=result.get("destination", ""),
                                    key=f"mail_destination_{job_id}_{view}")
    if st.button("Apply selected action", type="primary", key=f"mail_apply_{job_id}_{view}"):
        if operation == "keep":
            store.transition(job_id, "review", "done", result | {"note": "Kept in Inbox."})
        else:
            try:
                decision = approve_action(agent["settings"], result, operation, destination)
            except (OSError, ValueError) as error:
                st.error(str(error))
                return
            store.transition(job_id, "review", "queued", decision)
        st.rerun()


def render_mail_activity(store, agent):
    counts = store.counts(agent["id"])
    st.caption(
        f"Queued {counts.get('queued', 0) + counts.get('running', 0)} · "
        f"Review {counts.get('review', 0)} · Completed {counts.get('done', 0)} · "
        f"Failed {counts.get('failed', 0)}"
    )
    for job in store.jobs(agent["id"], ("queued", "running", "done", "skipped", "failed")):
        result = job["result"] or {}
        st.text(f"{job['status'].title()} · {result.get('subject', 'Inbox message')}")
        for field in ("note", "export"):
            if result.get(field):
                st.text(result[field])
        if job["error"]:
            st.text(job["error"])
        if job["status"] == "failed" and st.button("Retry", key=f"retry_mail_{job['id']}"):
            store.retry(job["id"])
            st.rerun()


def render_mail_settings(store, agent):
    settings = agent["settings"]
    with st.form(f"mail_settings_{agent['id']}"):
        enabled = st.checkbox("Monitor the Inbox", value=bool(agent["enabled"]))
        model = st.text_input("Local Ollama text model", value=settings["model"],
                              help="Use an installed local model such as mistral, or leave blank to use rules.")
        saved = st.text_input("Saved mail folder or label", value=settings["saved_folder"])
        export = st.text_input("Local .eml export folder", value=settings["export_folder"])
        rules = st.text_area(
            "Rules, one per line", value=rules_text(settings["rules"]),
            placeholder="sender | example.com | file | Receipts\nsubject | payment due | action",
            help="Use sender, subject, or list. Actions are action, archive, file, save, export, trash, and unsubscribe.",
        )
        automatic = st.checkbox(
            "Automatically apply filing rules", value=settings["automatic"],
            help="Archive, file, save, and export rules can run automatically. Action-needed mail stays in review.",
        )
        if st.form_submit_button("Save email settings"):
            try:
                parsed = parse_rules(rules)
                if not saved.strip():
                    raise ValueError("Enter a saved folder or label.")
                if not export.strip() and any(rule["action"] == "export" for rule in parsed):
                    raise ValueError("Set a local .eml export folder before creating an export rule.")
            except ValueError as error:
                st.error(str(error))
            else:
                store.update_agent(agent["id"], enabled, settings | {
                    "model": model.strip(), "saved_folder": saved.strip(), "export_folder": export.strip(),
                    "rules": parsed, "automatic": automatic,
                })
                st.rerun()
