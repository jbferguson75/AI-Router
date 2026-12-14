"""Mailbox connections and atomic synchronization of email jobs."""

import json
import time
from uuid import uuid4


MAIL_KIND = "mail"


class MailState:
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS mail_accounts (
                    agent_id TEXT PRIMARY KEY REFERENCES agents(id),
                    identity TEXT NOT NULL,
                    address TEXT NOT NULL,
                    credentials TEXT NOT NULL,
                    cutoff REAL NOT NULL,
                    cursor TEXT
                )
            """)

    def account(self, agent_id):
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM mail_accounts WHERE agent_id = ?", (agent_id,)).fetchone()
        if row is None:
            return None
        return dict(row) | {"credentials": json.loads(row["credentials"]),
                            "cursor": json.loads(row["cursor"]) if row["cursor"] else {}}

    def addresses(self):
        with self.store.connect() as db:
            return dict(db.execute("SELECT agent_id, address FROM mail_accounts").fetchall())

    def calendar_addresses(self):
        with self.store.connect() as db:
            return dict(db.execute(
                """SELECT agent_id, address FROM mail_accounts
                   WHERE json_extract(credentials, '$.calendar_access') = 1"""
            ).fetchall())

    def bind(self, agent_id, identity, address, credentials, backfill_days):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM agents WHERE id = ?", (agent_id,)).fetchone():
                raise ValueError("This email organizer was deleted. Create another organizer to connect this mailbox.")
            row = db.execute(
                "SELECT identity FROM mail_accounts WHERE agent_id = ?", (agent_id,),
            ).fetchone()
            if row and row["identity"] != identity:
                raise ValueError("This agent is linked to a different mailbox. Create another agent for this account.")
            db.execute(
                """INSERT INTO mail_accounts (agent_id, identity, address, credentials, cutoff)
                   VALUES (?, ?, ?, ?, ?) ON CONFLICT(agent_id) DO UPDATE SET
                   address = excluded.address, credentials = excluded.credentials""",
                (agent_id, identity, address, json.dumps(credentials),
                 time.time() - backfill_days * 86400),
            )

    def refresh(self, agent_id, previous, current):
        with self.store.connect() as db:
            return db.execute(
                "UPDATE mail_accounts SET credentials = ? WHERE agent_id = ? AND credentials = ?",
                (json.dumps(current), agent_id, json.dumps(previous)),
            ).rowcount == 1

    def save_page(self, agent_id, message_ids, cursor):
        now = time.time()
        with self.store.connect() as db:
            account = db.execute("UPDATE mail_accounts SET cursor = ? WHERE agent_id = ?",
                                 (json.dumps(cursor), agent_id))
            if not account.rowcount:
                return
            db.executemany(
                """INSERT INTO jobs (id, agent_id, item, version, updated)
                   VALUES (?, ?, ?, 'mail-v1', ?) ON CONFLICT(agent_id, item, version) DO NOTHING""",
                ((uuid4().hex, agent_id, message_id, now) for message_id in message_ids),
            )

    def review(self, agent_id, view, limit=50):
        filters = {
            "action": "json_extract(result, '$.needs_action') = 1",
            "unsubscribe": """NULLIF(json_extract(result, '$.list_id'), '') IS NOT NULL
                              AND COALESCE(json_extract(result, '$.unsubscribe_reviewed'), 0) = 0""",
            "all": "1",
        }
        with self.store.connect() as db:
            rows = db.execute(
                f"""SELECT * FROM jobs WHERE agent_id = ? AND status = 'review'
                    AND ({filters[view]}) ORDER BY updated DESC LIMIT ?""",
                (agent_id, limit),
            )
            return [self.store.decode_job(row) for row in rows]

    def finish_unsubscribe(self, agent_id, list_key):
        # Keep other triage recommendations for these messages in the normal review queue.
        with self.store.connect() as db:
            db.execute(
                """UPDATE jobs SET result = json_set(result, '$.unsubscribe_reviewed', 1)
                   WHERE agent_id = ? AND status = 'review'
                   AND json_extract(result, '$.list_id') = ?""",
                (agent_id, list_key),
            )
