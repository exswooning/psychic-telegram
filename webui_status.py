"""Status snapshots (moved out of webui.py by concern, 16 Dec 2026).

Functions only: classes and state stay in webui and every one of its names is reached through `core`, so a test
that monkeypatches webui still reaches them. Imported by webui where this section was."""
from __future__ import annotations

import threading
import time

import webui as core


def _compute_status(account_id: int | None = None) -> dict:
    if core.State is None or core.build_steps is None:
        return {"error": "wizard.py could not be imported; run from the repo root"}
    return core._status_uncached(account_id)


def _refresh_snapshot(key=None, account_id: int | None = None) -> None:
    try:
        data = core._compute_status(account_id)
        with core._snap_lock:
            core._snaps[key] = {"data": data, "at": time.time()}
    finally:
        with core._snap_lock:
            core._snap_busy.discard(key)


def check_step(n: int) -> dict:
    """
    Re-evaluate one step, now, and say whether it is satisfied.

    Deliberately synchronous and uncached: this is the operator asking "did
    what I just did work?", and the answer has to reflect the last thirty
    seconds, not a snapshot taken before they went to the Admin Console.
    """
    core._invalidate_all()
    try:
        data = core._compute_status()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"could not evaluate: {exc}"}
    if data.get("error"):
        return {"ok": False, "error": data["error"]}

    step = next((s for s in data["steps"] if s["n"] == n), None)
    if not step:
        return {"ok": False, "error": f"no step {n}"}

    state = step["state"]
    satisfied = state in ("done", "skip")
    return {
        "ok": satisfied,
        "state": state,
        "title": step["title"],
        "detail": step.get("note") or "",
        "msg": ("satisfied" if state == "done" else
                "not needed for this run" if state == "skip" else
                "still outstanding"),
    }


def _invalidate_all() -> None:
    """Both caches. A button press that only clears one leaves half the
    dashboard reporting the world as it was before the press."""
    core.invalidate_status()
    core.invalidate_spa_cache()


def invalidate_status() -> None:
    """
    Drop the cached snapshot so the next poll recomputes.

    Anything that changes what the steps *mean* has to call this. Without it a
    configuration change is invisible for up to STATUS_TTL seconds -- switching
    run mode appeared to do nothing at all, because the answer had already been
    computed under the old setting and was simply replayed.
    """
    # Every tenant's entry, not just the caller's: what changed is env.sh
    # or the run mode, which is a property of the box.
    with core._snap_lock:
        for entry in core._snaps.values():
            entry["at"] = 0.0


def status_payload(account_id: int | None = None) -> dict:
    """The cached snapshot for one account. Never blocks on a preflight."""
    key = account_id
    with core._snap_lock:
        entry = core._snaps.get(key)
        data = entry["data"] if entry else None
        age = time.time() - entry["at"] if entry else 0.0

    if data is None:
        # First call for this account: nothing to show yet, so pay for it
        # once rather than answering with another tenant's numbers.
        with core._snap_lock:
            core._snap_busy.add(key)
        core._refresh_snapshot(key, account_id)
        with core._snap_lock:
            return dict(core._snaps[key]["data"], stale=False)

    with core._snap_lock:
        refresh = age > core.STATUS_TTL and key not in core._snap_busy
        if refresh:
            core._snap_busy.add(key)
    if refresh:
        threading.Thread(target=core._refresh_snapshot, args=(key, account_id),
                         daemon=True).start()

    return dict(data, stale=age > core.STATUS_TTL, age=round(age, 1))
