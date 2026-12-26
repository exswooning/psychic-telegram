"""
follow_ons.py -- what a cleanly finished job still owes, kept until each follow-on has started (lesson 129).

A job's follow-ons (Google's import after a split run, a repair, the check after the import) survived an API restart
while the job ran (active_jobs.then_json, reattached at start-up), but the waiter freed the slot, deleting that row,
before it started them: an API that died in that moment lost the import silently. Now they are written here first
and marked once started; api_server starts the ones still owed at its next start-up. A follow-on that starts twice
is refused by admission or finds nothing owed; one never started is the loss this prevents.
"""
from __future__ import annotations

import control_plane_db as cpdb


def owe(account_id: int | None, after_job: str, kinds: list[str]) -> list[int]:
    with cpdb.rw() as c:
        return [int(c.execute("INSERT INTO owed_follow_ons(account_id, after_job, kind) VALUES (?,?,?)",
                              (account_id, after_job, k)).lastrowid) for k in kinds]


def started(row_id: int, detail: str = "started") -> None:
    with cpdb.rw() as c:
        c.execute("UPDATE owed_follow_ons SET started_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'), detail=? "
                  "WHERE id=?", (detail[:300], row_id))


def pending() -> list[dict]:
    with cpdb.ro() as c:
        return [dict(r) for r in c.execute("SELECT id, account_id, after_job, kind, owed_at FROM owed_follow_ons "
                                           "WHERE started_at IS NULL ORDER BY id")]
