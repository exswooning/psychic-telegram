"""
mirror_scheduler.py
===================
The mirror's per-pair settings, and the loop in api_server that starts its cycles.

A cycle is started as the job "mirror" through job_admission, exactly like a
migration, so it queues behind other jobs, shows on Jobs, can be stopped there and
lands on History. The scheduler only decides WHEN: an enabled pair whose interval has
passed since its last cycle started, and which has no mirror job running or queued.
The cycle itself refuses to overlap another (MigrationDB.mirror_cycle_start), so a
manual "Run a cycle now" racing a due one cannot run twice.

It also watches the result. A pair whose last good cycle is more than LAG_INTERVALS
intervals old opens an incident; once a night it starts a tally of every enabled pair,
which counts both tenants item by item and catches drift a change feed cannot see.
"""
from __future__ import annotations

import json

import logging
from datetime import datetime, timezone
from typing import Callable, Optional

import control_plane_db as cpdb

log = logging.getLogger(__name__)

MIN_INTERVAL_MIN = 5
DEFAULTS = {"enabled": False, "interval_min": 15, "deletion_mode": "mirror",
            "cap_pct": 2.0, "deletions_paused": False, "enabled_at": None,
            "last_started_at": None, "last_tally_on": None, "updated_at": None,
            "updated_by": None}
# Why a source without an administrator has none (api_server._adminless): said where it is switched on or started.
NEEDS_ADMIN = ("The mirror needs an administrator of the old Workspace: without one nobody can say who is new there, or see every "
               "shared drive. Use \"Keep the new Workspace up to date\" on the Migration page instead: it migrates whatever is new.")
LAG_INTERVALS = 3
# Consecutive cycles with errors before the mirror is called failing.
FAILING_CYCLES = 3
# 21:00 UTC is 02:45 on the box's own (Nepal) clock -- its quietest hour.
NIGHTLY_TALLY_HOUR_UTC = 21


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(iso: Optional[str]) -> Optional[float]:
    if not iso:
        return None
    try:
        return datetime.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _row(r) -> dict:
    out = dict(DEFAULTS)
    if r is not None:
        out.update(dict(r))
    out["enabled"] = bool(out["enabled"])
    out["deletions_paused"] = bool(out["deletions_paused"])
    out["cap_pct"] = float(out["cap_pct"])
    out["interval_min"] = int(out["interval_min"])
    try:
        out["users"] = json.loads(out["users"]) if out.get("users") else None
    except ValueError:
        out["users"] = None
    return out


def get_settings(account_id: Optional[int]) -> dict:
    try:
        with cpdb.ro() as c:
            r = c.execute("SELECT * FROM mirror_settings WHERE account_id=?",
                          (account_id,)).fetchone()
    except Exception:      # noqa: BLE001 - a control plane without the table yet
        r = None
    out = _row(r)
    out["account_id"] = account_id
    return out


def save_settings(account_id: int, *, enabled: bool, interval_min: int, deletion_mode: str,
                  cap_pct: float, by: str, users: Optional[list] = None) -> dict:
    """`users`: the users this mirror follows -- one migration's -- or None for
    every user a migration finished."""
    if interval_min < MIN_INTERVAL_MIN:
        raise ValueError(f"the interval is at least {MIN_INTERVAL_MIN} minutes")
    if deletion_mode not in ("mirror", "keep"):
        raise ValueError("deletion mode is 'mirror' or 'keep'")
    if not 0 < cap_pct <= 100:
        raise ValueError("the deletion cap is a percentage above 0 and at most 100")
    was = get_settings(account_id)
    enabled_at = was["enabled_at"] if (was["enabled"] and enabled) else (
        _now_iso() if enabled else None)
    with cpdb.rw() as c:
        c.execute(
            """INSERT INTO mirror_settings (account_id, enabled, interval_min, deletion_mode,
                   cap_pct, enabled_at, updated_at, updated_by, users) VALUES (?,?,?,?,?,?,?,?,?)
               ON CONFLICT(account_id) DO UPDATE SET enabled=excluded.enabled,
                   interval_min=excluded.interval_min, deletion_mode=excluded.deletion_mode,
                   cap_pct=excluded.cap_pct, enabled_at=excluded.enabled_at,
                   updated_at=excluded.updated_at, updated_by=excluded.updated_by,
                   users=excluded.users""",
            (account_id, int(enabled), int(interval_min), deletion_mode, float(cap_pct),
             enabled_at, _now_iso(), by,
             json.dumps(sorted({u.strip().lower() for u in users if u.strip()})) if users else None))
    return get_settings(account_id)


def set_paused(account_id: Optional[int], paused: bool) -> None:
    with cpdb.rw() as c:
        c.execute("INSERT INTO mirror_settings (account_id, deletions_paused) VALUES (?,?) "
                  "ON CONFLICT(account_id) DO UPDATE SET deletions_paused=excluded.deletions_paused",
                  (account_id, int(paused)))


def hold_deletions(account_id: Optional[int], held: int, cap: int) -> None:
    """A cycle found more deletions than the cap: none applied, the pair's deletions
    pause, and a person is asked -- the Mirror page offers Apply or Keep."""
    set_paused(account_id, True)
    try:
        import run_watch
        run_watch.open_incident(
            kind="mirror_deletions_held", severity="warn", account_id=account_id,
            job_name="mirror", fingerprint=f"mirror-held-{account_id}",
            title=f"Mirror held {held} deletion(s) for a decision",
            summary=(f"A mirror cycle found {held} item(s) deleted on the source -- more than "
                     f"this pair's cap of {cap}. None were applied and the pair's deletions "
                     f"are paused. Open the Mirror page to apply them (each goes to the "
                     f"target's bin, recoverable for 30 days) or keep them."))
    except Exception as exc:      # noqa: BLE001 - the hold stands without its incident
        log.warning("could not open the held-deletions incident: %s", exc)


def last_cycles(ledger_path: str) -> dict:
    """When this pair's newest cycle started and its newest good one finished (epochs)."""
    import sqlite3
    try:
        with cpdb.ro(ledger_path) as conn:
            last = conn.execute("SELECT started_at FROM mirror_cycles ORDER BY id DESC LIMIT 1").fetchone()
            good = conn.execute("SELECT finished_at FROM mirror_cycles WHERE status IN ('ok','partial') "
                                "AND finished_at IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
            recent = conn.execute("SELECT errors FROM mirror_cycles WHERE finished_at IS NOT NULL "
                                  "ORDER BY id DESC LIMIT ?", (FAILING_CYCLES,)).fetchall()
    except sqlite3.OperationalError:      # a ledger from before the mirror
        return {}
    return {"started": _epoch(last["started_at"]) if last else None,
            "good": _epoch(good["finished_at"]) if good else None,
            "recent_errors": [_errors(r["errors"]) for r in recent]}


def _errors(raw) -> list:
    try:
        return list(json.loads(raw or "[]"))
    except (TypeError, ValueError):
        return [str(raw)]


def failing(last: dict) -> list | None:
    """The newest cycle's errors when the last FAILING_CYCLES cycles all had some, else None.
    A partial cycle counts as good for lag -- one stray error in a big cycle is not lag --
    so without this a pair whose every cycle failed (live: 5 days of Drive 401 on the
    source, 1,250 cycles) read as healthy."""
    recent = last.get("recent_errors") or []
    if len(recent) >= FAILING_CYCLES and all(recent[:FAILING_CYCLES]):
        return recent[0]
    return None


def lag_since(s: dict, last: dict) -> Optional[float]:
    """Where lag is measured from: the last good cycle, or switching the mirror on if
    that is later -- hours spent switched off are not hours behind (live, re-enabling
    a pair opened "317 minutes behind" before its first cycle had a chance to run)."""
    return max([t for t in (last.get("good"), _epoch(s["enabled_at"])) if t], default=None)


def enabled_pairs() -> list[dict]:
    try:
        with cpdb.ro() as c:
            rows = c.execute("SELECT * FROM mirror_settings WHERE enabled=1 AND account_id NOT IN "      # approved: ended
                             "(SELECT account_id FROM migration_lifecycle WHERE approved_at IS NOT NULL AND torn_down_at IS NULL)").fetchall()
    except Exception:      # noqa: BLE001
        return []
    return [{**_row(r), "account_id": r["account_id"]} for r in rows]


def _mark(account_id: int, column: str, value: str) -> None:
    with cpdb.rw() as c:
        c.execute(f"UPDATE mirror_settings SET {column}=? WHERE account_id=?", (value, account_id))


class Scheduler:
    """One look at every enabled pair. Everything with a side effect is passed in, so a
    test drives it with plain functions and a clock."""

    def __init__(self, *, start_cycle: Callable[[int], tuple[bool, str]],
                 start_tally: Callable[[int], tuple[bool, str]],
                 is_busy: Callable[[int], bool],
                 last_cycles: Callable[[int], dict],
                 open_incident: Optional[Callable[..., object]] = None,
                 now: Optional[Callable[[], float]] = None):
        import time
        self.start_cycle, self.start_tally = start_cycle, start_tally
        self.is_busy, self.last_cycles = is_busy, last_cycles
        self.open_incident = open_incident
        self.now = now or time.time

    def tick(self) -> dict:
        now = self.now()
        out: dict = {"started": [], "lagging": [], "tallied": []}
        for s in enabled_pairs():
            aid = s["account_id"]
            interval = s["interval_min"] * 60
            last = self.last_cycles(aid) or {}
            ref = max([t for t in (last.get("started"), _epoch(s["last_started_at"])) if t],
                      default=None)
            if (ref is None or now - ref >= interval) and not self.is_busy(aid):
                ok, detail = self.start_cycle(aid)
                if ok:
                    _mark(aid, "last_started_at", datetime.fromtimestamp(
                        now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
                    out["started"].append(aid)
                else:
                    log.info("mirror cycle for account %s not started: %s", aid, detail)
            good = lag_since(s, last)
            # Not while another job holds this account's slot: the mirror waits for it
            # by design (live: every migration over 15 minutes on a mirrored pair opened
            # "Mirror is 15 minutes behind"). The job itself is watched by the supervisor.
            if good and now - good > LAG_INTERVALS * interval and not self.is_busy(aid):
                out["lagging"].append(aid)
                if self.open_incident:
                    mins = int((now - good) // 60)
                    self.open_incident(
                        kind="mirror_lag", severity="warn", account_id=aid, job_name="mirror",
                        fingerprint=f"mirror-lag-{aid}",
                        title=f"Mirror is {mins} minutes behind",
                        summary=(f"The last good mirror cycle for this pair finished {mins} "
                                 f"minutes ago, more than {LAG_INTERVALS} intervals of "
                                 f"{s['interval_min']} minutes. Check the Mirror page and Jobs: a "
                                 f"cycle may be failing, stuck, or queued behind a long job."))
            errs = failing(last)
            if errs and self.open_incident:
                self.open_incident(
                    kind="mirror_failing", severity="error", account_id=aid, job_name="mirror",
                    fingerprint=f"mirror-failing-{aid}",
                    title=f"Mirror cycles are failing ({len(errs)} error(s) in each of the last "
                          f"{FAILING_CYCLES})",
                    summary=("Every one of the last mirror cycles ended with errors, so changes on "
                             "the source are not reaching the target. Newest: "
                             + "; ".join(str(e)[:300] for e in errs[:3])))
            day = datetime.fromtimestamp(now, timezone.utc)
            import background_delta
            if (not background_delta.config(aid).get("background") and
                    day.hour == NIGHTLY_TALLY_HOUR_UTC and s["last_tally_on"] != day.date().isoformat()):
                ok, _d = self.start_tally(aid)
                if ok:
                    _mark(aid, "last_tally_on", day.date().isoformat())
                    out["tallied"].append(aid)
        return out
