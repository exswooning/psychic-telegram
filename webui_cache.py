"""Cache for the SPA reads that scan the ledger (moved out of webui.py by concern, 16 Dec 2026).

Functions only: classes and state stay in webui and every one of its names is reached through `core`, so a test
that monkeypatches webui still reaches them. Imported by webui where this section was."""
from __future__ import annotations

import account_context
import control_plane_db as cpdb
import threading
import time

import webui as core


def _stamp(account_id: int | None) -> tuple:
    """Everything a stable payload reads, without reading it: the ledger's files, the job's
    start and end, and the day (gb_today starts again at midnight UTC)."""
    return (cpdb.ledger_stamp(account_context.db_path(account_id)), core.JOB.started, core.JOB.finished,
            time.strftime("%Y-%m-%d", time.gmtime()))


def _cached_payload(name: str, fn, account_id: int | None, stable: bool = False):
    """fn(account_id), memoised per (reader, account) for SPA_TTL seconds.

    The first call for a key pays for itself -- there is nothing to show yet
    and a wrong answer is worse than a slow one. Every later call is served
    from the entry while a single background thread refreshes it, so N
    pollers cost the same as one. stable: fn reads nothing _stamp does not
    cover, so while the stamp is unchanged the entry stands (SPA_MAX_STALE).
    """
    key = (name, account_id)
    now = time.time()
    with core._spa_lock:
        entry = core._spa_cache.get(key)

    if entry is None:
        stamp = core._stamp(account_id) if stable else None   # before the read: a write during it shows next time
        t0 = time.monotonic()
        data = fn(account_id)
        with core._spa_lock:
            core._spa_cache[key] = {"data": data, "at": time.time(), "built": time.time(),
                               "cost": time.monotonic() - t0, "stamp": stamp}
        return data

    if now - entry["at"] > max(core.SPA_TTL, entry.get("cost", 0.0) * core.SPA_COST_MULTIPLE):
        if (stable and now - entry.get("built", 0.0) < core.SPA_MAX_STALE
                and entry.get("stamp") == core._stamp(account_id)):
            with core._spa_lock:
                entry["at"] = now          # nothing it reads has changed: it still stands
            return entry["data"]
        with core._spa_lock:
            start = key not in core._spa_busy
            if start:
                core._spa_busy.add(key)

        def _refresh() -> None:
            try:
                stamp = core._stamp(account_id) if stable else None
                t0 = time.monotonic()
                data = fn(account_id)
                with core._spa_lock:
                    core._spa_cache[key] = {"data": data, "at": time.time(), "built": time.time(),
                                       "cost": time.monotonic() - t0, "stamp": stamp}
            except Exception as exc:      # noqa: BLE001
                # Keep serving the stale entry: a failed refresh is not a
                # reason to blank a dashboard that was working a moment ago.
                core.log.warning("could not refresh %s for account %s: %r",
                            name, account_id, exc)
            finally:
                with core._spa_lock:
                    core._spa_busy.discard(key)

        if start:
            threading.Thread(target=_refresh, daemon=True).start()

    return entry["data"]


def invalidate_spa_cache() -> None:
    """Drop it, so the next poll recomputes. Anything that changes what
    these describe -- a launch, a stop, a reset -- should call this, or the
    UI looks frozen for up to SPA_TTL after a button press."""
    with core._spa_lock:
        core._spa_cache.clear()


def _RUN_MODES() -> dict:
    from wizard import RUN_MODES

    return {k: {"label": v["label"], "blurb": v["blurb"],
                "setup": v.get("setup", []),
                "requires": v.get("requires", []),
                "runs": v.get("runs", [])}
            for k, v in RUN_MODES.items()}


def _status_uncached(account_id: int | None = None) -> dict:
    st = core.State(account_id=account_id)
    steps = core.build_steps(st)
    ok, failed, users_done = st.migration_progress()
    return {
        "env": {k: st.env.get(k, "") for k in
                ("SOURCE_DOMAIN", "TARGET_DOMAIN", "AUTH_MODE", "TRANSFER_MODE")},
        "steps": [{"n": s["n"], "title": s["title"], "state": s["state"],
                   "note": s.get("note", ""),
                   # The wizard UI shows one step at a time, so it needs the
                   # explanatory text too -- not just the status line.
                   "help": s.get("help", []),
                   "auto": s.get("auto", ""),
                   "manual": bool(s.get("manual")),
                   "skipped": bool(s.get("skipped")),
                   "actions": [a for a in core.STEP_ACTIONS.get(s["n"], []) if a in core.ACTIONS]}
                  for s in steps],
        # Skipped steps are neither done nor outstanding, so counting them in
        # the total would leave every run stuck below 100%.
        "done": sum(1 for s in steps if s["state"] == "done"),
        "total": sum(1 for s in steps if s["state"] != "skip"),
        "migrated": ok, "failed": failed,
        "users_done": users_done, "users_total": st.identities_loaded(),
    }
