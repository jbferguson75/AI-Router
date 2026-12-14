"""Report live progress for a job without changing its retry state."""

import json
import time


class ToolProgress:
    def __init__(self, store, job):
        self.store = store
        self.job_id = job["id"]
        self.stage = None
        self.reported = 0

    def __call__(self, stage, completed=0, total=None, current=None):
        now = time.monotonic()
        if stage == self.stage and completed != total and now - self.reported < 0.5:
            return
        self.stage, self.reported = stage, now
        payload = {"stage": stage, "completed": completed, "total": total, "current": current}
        with self.store.connect() as db:
            db.execute("""UPDATE jobs SET result = json_set(COALESCE(result, '{}'), '$.progress', json(?))
                WHERE id = ? AND status = 'running'""", (json.dumps(payload), self.job_id))
