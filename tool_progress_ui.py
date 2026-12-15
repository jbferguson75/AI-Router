"""Live status shared by the one-off Tools pages."""

from pathlib import Path

import streamlit as st


@st.fragment(run_every="2s")
def render_tool_progress(store, job_id, label, *, group=None, rendered_status=None):
    counts, running = {}, None
    awaiting_review = 0
    with store.connect() as db:
        row = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            return
        job = store.decode_job(row)
        if group:
            condition = "version = ? AND id != ?"
            args = (job["agent_id"], job_id, job_id)
            if group == "deletion":
                condition = "json_extract(result, '$.scan') = ? AND json_extract(result, '$.deletion_action') = 'screen'"
                args = (job["agent_id"], job_id)
                awaiting_review = db.execute("""SELECT COUNT(*) FROM jobs WHERE agent_id = ?
                    AND json_extract(result, '$.scan') = ? AND status = 'deletion_review'""", args).fetchone()[0]
            elif group == "location":
                condition = "json_extract(result, '$.scan') = ? AND json_extract(result, '$.apply_correction') = 1"
                args = (job["agent_id"], job_id)
                awaiting_review = db.execute("""SELECT COUNT(*) FROM jobs WHERE agent_id = ? AND version = ?
                    AND status = 'location_tool_review'""", args).fetchone()[0]
            counts = dict(db.execute(f"SELECT status, COUNT(*) FROM jobs WHERE agent_id = ? AND {condition} GROUP BY status",
                                     args))
            current = db.execute(f"SELECT * FROM jobs WHERE agent_id = ? AND {condition} AND status = 'running' LIMIT 1",
                                 args).fetchone()
            running = store.decode_job(current) if current else None

    if rendered_status in ("queued", "running") and job["status"] in ("done", "failed"):
        st.rerun()

    if job["status"] == "queued":
        st.caption(f"{label} queued")
        if job["error"]:
            st.warning(f"Waiting to retry · {job['error']}")
        if store.worker_running() is False:
            st.info("The local worker is offline. Start AI Router’s worker to run queued tools.")
        return
    if job["status"] == "running":
        show_job_progress(job, label)
        return
    if job["status"] == "failed":
        st.caption(f"{label} failed")
        return
    if not group:
        st.caption(f"{label} complete")
        return

    pending = counts.get("queued", 0) + counts.get("running", 0)
    failed = counts.get("failed", 0)
    if group == "deletion":
        total = job["result"].get("scheduled", 0)
        finished = max(0, total - pending - failed)
    else:
        finished = sum(counts.get(status, 0) for status in ("done", "skipped", "location_tool_reviewed"))
        total = finished + pending + failed
    if total:
        progress_label = f"{label} · {finished} of {total} finished · {pending} pending · {failed} failed"
        if skipped := counts.get("skipped", 0):
            progress_label += f" · {skipped} skipped"
        st.progress(min((finished + failed) / total, 1.0), text=progress_label)
    elif counts.get("backfill_date_review") or counts.get("backfill_ready"):
        st.caption("Preview ready")
    elif group == "location":
        st.caption("Location scan complete")
    else:
        st.caption(f"{label} complete")
    if awaiting_review:
        st.caption(f"{awaiting_review} photos awaiting your review")
    if running:
        show_job_progress(running, "Working on photo")


def show_job_progress(job, fallback):
    result = job["result"] or {}
    progress = result.get("progress", {})
    stage = progress.get("stage", fallback)
    current = progress.get("current") or (Path(result["path"]).name if result.get("path") else None)
    completed, total = progress.get("completed", 0), progress.get("total")
    label = f"{stage} · {completed} of {total}" if total else f"{stage} · {completed} checked" if completed else stage
    if current:
        label = f"{label} · {current}"
    if total:
        st.progress(min(completed / total, 1.0), text=label)
    else:
        st.caption(label)
