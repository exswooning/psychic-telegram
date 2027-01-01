"""
catch_up.py -- a migration's catch-up every half hour or every N hours, until it is approved or a domain switch is recorded.

Between the bulk copy and the cutover the client still works in the old Workspace, so new mail and files keep
arriving there. A Delta every N hours (split mail, then Google's import for the rest) keeps the new Workspace close,
so the run after the switch is short. Set on the Migration page; the API's scheduled-runs loop starts each one
through the Delta endpoint, gated and audited like a click (api_server._start_due_catch_ups). infinexcreation.com
ran on a box timer first (lesson 135).

The next one is due N hours after the account's last Delta, however that started (a click, a box timer, this
schedule), so two of them never double up; a due one waits while any job of the account runs or waits. One that takes
longer than the time between two is followed by the next at once.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import control_plane_db as cpdb

_FMT = "%Y-%m-%dT%H:%M:%SZ"


def _now(now: datetime | None = None) -> datetime:
    return now or datetime.now(timezone.utc)


def _parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def words(hours: float) -> str:
    return {0.5: "every half hour", 1: "every hour"}.get(hours, f"every {hours:g} hours")


def set_every(account_id: int, hours: float, by: str, now: datetime | None = None) -> None:
    """Every `hours` hours (0.5, half an hour, to 168); 0 turns the schedule off."""
    with cpdb.rw() as c:
        if not hours:
            c.execute("DELETE FROM catch_up_schedules WHERE account_id=?", (account_id,))
            return
        c.execute("INSERT INTO catch_up_schedules(account_id, every_hours, set_by, set_at) VALUES (?,?,?,?) "
                  "ON CONFLICT(account_id) DO UPDATE SET every_hours=excluded.every_hours, set_by=excluded.set_by, "
                  "set_at=excluded.set_at", (account_id, hours, by, _now(now).strftime(_FMT)))


def undecided(account_id: int) -> bool:
    """Nobody has chosen yet whether what is new is brought over: there is no schedule, and nobody switched one off. Nothing
    said so, while the message to the client promises it (lesson 278)."""
    with cpdb.ro() as c:
        return not any(c.execute(sql, (x,)).fetchone() for sql, x in (
            ("SELECT 1 FROM catch_up_schedules WHERE account_id=?", account_id),
            ("SELECT 1 FROM operator_actions_log WHERE action='catch_up.settings' AND target=?", f"account:{account_id}")))


def _stopped(c, account_id: int, set_at: datetime) -> str | None:
    import lifecycle
    if lifecycle.state(account_id).get("approved_at"):
        return "the migration is approved"
    switch = _parse(c.execute("SELECT MAX(recorded_at) FROM domain_renames WHERE account_id=?",
                              (account_id,)).fetchone()[0])
    if switch and switch >= set_at:
        return "a domain switch was recorded: its final Delta covers the rest"
    return None


def state(account_id: int) -> dict:
    """The schedule as the Migration page shows it: every N hours (0 = off), the last and next catch-up, and why it
    stopped, if it did."""
    with cpdb.ro() as c:
        row = c.execute("SELECT * FROM catch_up_schedules WHERE account_id=?", (account_id,)).fetchone()
        if not row:
            return {"everyHours": 0}
        last_delta = c.execute("SELECT MAX(started_at) FROM run_events WHERE account_id=? AND job_name='delta' "
                               "AND event='started'", (account_id,)).fetchone()[0]
        last = max(filter(None, (_parse(row["last_started_at"]), _parse(last_delta))), default=None)
        set_at = _parse(row["set_at"])
        stopped = _stopped(c, account_id, set_at)
    nxt = last + timedelta(hours=row["every_hours"]) if last else set_at
    return {"everyHours": row["every_hours"], "setBy": row["set_by"], "setAt": row["set_at"],
            "lastCatchUpAt": last.strftime(_FMT) if last else None, "nextAt": nxt.strftime(_FMT),
            "lastResult": row["last_result"], "stopped": stopped}


def due(now: datetime | None = None) -> list[int]:
    """Accounts whose next catch-up is now or past and whose schedule has not stopped."""
    with cpdb.ro() as c:
        ids = [r[0] for r in c.execute("SELECT account_id FROM catch_up_schedules")]
    out = []
    for aid in ids:
        s = state(aid)
        if not s["stopped"] and _parse(s["nextAt"]) <= _now(now):
            out.append(aid)
    return out


def note(account_id: int, result: str, started: bool = False, now: datetime | None = None) -> None:
    with cpdb.rw() as c:
        if started:
            c.execute("UPDATE catch_up_schedules SET last_result=?, last_started_at=? WHERE account_id=?",
                      (result[:300], _now(now).strftime(_FMT), account_id))
        else:
            c.execute("UPDATE catch_up_schedules SET last_result=? WHERE account_id=?", (result[:300], account_id))


def window_days(account_id: int, now: datetime | None = None) -> int:
    """The Delta's look-back: back to the start of the last run that read everyone's mail and calendar and exited 0,
    and a day to spare; 2 to 90 (what a Delta takes), 90 when none is recorded. Counted from the schedule it was 2
    days however long the box had been off or the runs had failed (lesson 155)."""
    import run_watch
    last = run_watch.last_full_run(account_id)
    return 90 if last is None else max(2, min(90, (_now(now) - last).days + 2))
