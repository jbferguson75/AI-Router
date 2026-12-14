"""Show today's appointments and items that need attention."""

from contextlib import closing
from datetime import datetime, time, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from urllib.parse import urlsplit

import streamlit as st

import agent_store
from agent_controls import agent_labels, agent_tabs_key, render_delete_agent, select_agent
from daily_agent import BRIEF_VERSION, DAILY_KIND, DailyState, daily_settings, local_now
from document_agent import DOCUMENT_KIND
from mail_state import MAIL_KIND, MailState
from mail_ui import mailbox_url
from photo_agent import PHOTO_KIND


def navigate(kind):
    st.session_state["main_page"] = "Agents"
    st.session_state["agent_type"] = kind


def render_daily_planners(store):
    state = DailyState(store)
    planners = {agent["id"]: agent for agent in store.agents() if agent["kind"] == DAILY_KIND}
    with st.expander("Create a daily planner", expanded=not planners):
        with st.form("create_daily_planner"):
            name = st.text_input("Planner name", value="Daily planner", max_chars=60)
            zone = st.text_input("Time zone", value=st.context.timezone or "UTC")
            scheduled = st.time_input("Daily briefing time", value=time(7))
            if st.form_submit_button("Create daily planner", type="primary"):
                try:
                    if not name.strip():
                        raise ValueError("Enter a planner name.")
                    settings = daily_settings(zone.strip(), scheduled.isoformat())
                    planner_id = store.create_agent(DAILY_KIND, name, settings)
                except ValueError as error:
                    st.error(str(error))
                else:
                    st.session_state["selected_daily_planner"] = planner_id
                    st.rerun()
    if not planners:
        return
    planner_id = select_agent("Planner", agent_labels(planners.values()), "selected_daily_planner")
    planner = planners[planner_id]
    view, settings_tab = st.tabs(("Today's list", "Settings"), key=agent_tabs_key(planner_id), on_change="rerun")
    with view:
        render_brief(state, planner)
    with settings_tab:
        render_settings(store, planner)
        render_delete_agent(store, planner, "selected_daily_planner")


def render_settings(store, planner):
    settings = planner["settings"]
    agents = store.agents()
    email = {agent["id"]: agent["name"] for agent in agents if agent["kind"] == MAIL_KIND}
    photos = {agent["id"]: agent["name"] for agent in agents if agent["kind"] == PHOTO_KIND}
    documents = {agent["id"]: agent["name"] for agent in agents if agent["kind"] == DOCUMENT_KIND}
    calendars = MailState(store).calendar_addresses()
    sources = {
        "calendar_sources": ("Calendars", calendars),
        "email_sources": ("Email organizers", email),
        "photo_sources": ("Photo organizers", photos),
        "document_sources": ("Document organizers", documents),
    }
    with st.form(f"settings_{planner['id']}"):
        enabled = st.checkbox("Generate a daily briefing", value=bool(planner["enabled"]))
        zone = st.text_input("Time zone", value=settings["zone"])
        scheduled = st.time_input("Daily briefing time", value=time.fromisoformat(settings["time"]))
        updated = {}
        for key, (label, options) in sources.items():
            selected = settings.get(key)
            all_selected = st.checkbox(f"Include all {label.lower()}", value=selected is None,
                                       key=f"all_{key}_{planner['id']}")
            chosen = st.multiselect(label, list(options), format_func=options.get,
                                    default=[key for key in options if selected is None or key in selected])
            updated[key] = None if all_selected else chosen
        if not calendars:
            st.caption("To include appointments, connect Outlook.com or Gmail with calendar access.")
        if st.form_submit_button("Save planner settings"):
            try:
                updated |= daily_settings(zone.strip(), scheduled.isoformat())
            except ValueError as error:
                st.error(str(error))
            else:
                store.update_agent(planner["id"], enabled, updated)
                st.rerun()


def format_time(value):
    return datetime.fromisoformat(value).strftime("%I:%M %p").lstrip("0")


def appointment_link(event):
    value = event["url"]
    url = urlsplit(value)
    if event["provider"] == "gmail":
        google = url.hostname == "calendar.google.com" or (
            url.hostname == "www.google.com" and url.path.startswith("/calendar/")
        )
        if google and url.scheme == "https" and url.port in {443, None} and url.username is None:
            return value
    return mailbox_url(event["provider"], value)


def check_item(state, planner, day, key, checked):
    widget = f"daily_check_{planner['id']}_{day}_{key}"
    st.checkbox("Done", value=key in checked, key=widget, on_change=lambda: state.set_checked(
        planner["id"], day, key, st.session_state[widget],
    ))


def render_brief(state, planner):
    settings = planner["settings"]
    today = local_now(settings)
    day = today.date().isoformat()
    st.subheader(today.strftime("%A, %B %d"))
    st.caption(f"Daily briefing at {time.fromisoformat(settings['time']).strftime('%I:%M %p').lstrip('0')} · {settings['zone']}")
    st.button("Refresh status", key=f"daily_status_{planner['id']}")
    job = state.job(planner["id"], day)
    pending = job and job["status"] in {"queued", "running"}
    if planner["enabled"]:
        if st.button("Refresh today's list", disabled=bool(pending), key=f"daily_refresh_{planner['id']}"):
            state.refresh(planner["id"], day)
            st.rerun()
    else:
        st.caption("This planner is paused.")
    if pending:
        st.caption("The worker is preparing today's briefing.")
    elif job and job["status"] == "failed":
        st.error(job["error"])
    result = job["result"] if job and job["result"] else {}
    checked = state.checked(planner["id"], day)
    show_completed = st.checkbox("Show completed items", key=f"show_done_{planner['id']}")

    st.markdown("### Appointments")
    for error in result.get("calendar_errors", []):
        st.warning(error)
    appointments = [event for event in result.get("appointments", [])
                    if show_completed or event["key"] not in checked]
    if not result:
        st.caption("Today's calendar will appear when the briefing runs.")
    elif not result.get("calendar_count"):
        st.caption("Connect or select an Outlook.com or Gmail calendar in Settings.")
    elif not appointments and not result.get("calendar_errors"):
        st.caption("No remaining appointments today.")
    for event in appointments:
        main, check = st.columns([5, 1])
        with main:
            hours = "All day" if event["all_day"] else f"{format_time(event['start'])} – {format_time(event['end'])}"
            st.text(f"{hours} · {event['title']}")
            st.text(" · ".join(part for part in (event.get("location"), event["source"]) if part))
            try:
                url = appointment_link(event)
            except ValueError:
                url = ""
            if url:
                st.link_button("Open in calendar", url, key=f"event_link_{planner['id']}_{event['key']}")
        with check:
            check_item(state, planner, day, event["key"], checked)

    for kind, heading, route in (
        (MAIL_KIND, "Email needing attention", "Email"),
        (PHOTO_KIND, "Photos needing attention", "Photos"),
        (DOCUMENT_KIND, "Documents needing attention", "Documents"),
    ):
        st.markdown(f"### {heading}")
        jobs, count = state.attention(planner, day, kind, include_checked=show_completed)
        if not jobs:
            st.caption("Nothing waiting for attention.")
        else:
            st.button(f"Open {route.lower()} organizers", on_click=navigate, args=(route,),
                      key=f"go_to_{kind}_{planner['id']}")
            if count > len(jobs):
                st.caption(f"Showing {len(jobs)} of {count} items.")
        for work in jobs:
            main, check = st.columns([5, 1])
            result = work["result"] or {}
            with main:
                if kind == MAIL_KIND:
                    st.text(result.get("subject", "(No subject)"))
                    st.text(" · ".join(part for part in (result.get("sender"), work["source"]) if part))
                    for label in ("action", "deadline"):
                        if result.get(label):
                            st.text(f"{label.capitalize()} · {result[label]}")
                    url = mailbox_url(work["provider"], result.get("url", ""))
                    if url:
                        st.link_button("Open original email", url, key=f"daily_mail_link_{planner['id']}_{work['id']}")
                else:
                    st.text(f"{Path(work['item']).name} · {work['source']}")
                    st.text("Processing failed" if work["status"] == "failed" else "Waiting for review")
            with check:
                check_item(state, planner, day, f"{kind}:{work['id']}", checked)


@st.fragment(run_every="1min")
def daily_notice():
    """Show a reminder in an open app session without reading a live provider."""
    path = agent_store.DATA_DIR / "agents.sqlite3"
    if not path.is_file():
        return
    since = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
            rows = db.execute(
                """SELECT a.id, a.settings, j.item, j.result FROM agents a
                   JOIN jobs j ON j.agent_id = a.id WHERE a.kind = ? AND a.enabled = 1
                   AND j.version = ? AND j.item >= ? AND j.result IS NOT NULL
                   ORDER BY j.updated DESC""",
                (DAILY_KIND, BRIEF_VERSION, since),
            ).fetchall()
    except sqlite3.Error:
        return
    seen = st.session_state.get("seen_daily_briefings", {})
    for agent_id, settings, day, payload in rows:
        if local_now(json.loads(settings)).date().isoformat() != day:
            continue
        result = json.loads(payload)
        if "generated" not in result:
            continue
        st.caption("Today's briefing is ready.")
        if seen.get(agent_id) != day:
            st.toast(f"Today's list has {len(result['appointments'])} appointments, "
                     f"{result['email_count']} emails, {result['photo_count']} photos, "
                     f"and {result.get('document_count', 0)} documents to review.")
            st.session_state["seen_daily_briefings"] = seen | {agent_id: day}
        return
