"""Launching heavy work: start it now, or stand it in line (moved out of webui.py by concern, 16 Dec 2026).

Functions only: classes and state stay in webui and every one of its names is reached through `core`, so a test
that monkeypatches webui still reaches them. Imported by webui where this section was."""
from __future__ import annotations

import accounts_auth
import job_admission
import job_queue
import logging
import os
import re

import webui as core


def _account_email(account_id: int | None) -> str:
    """Who asked. "operator" for the un-cookied legacy path, which is the
    honest label for it -- a queue whose every row says "" cannot tell one
    waiting tenant from another."""
    if account_id is None:
        return "operator"
    try:
        return (accounts_auth.get_account(account_id) or {}).get("email", "")
    except Exception:  # noqa: BLE001 - a name is never worth failing a launch
        logging.getLogger(core.__name__).debug("ignored an error", exc_info=True)
        return ""


def _env_overlay(env: dict | None) -> dict:
    """Only what this env changes about our own.

    The env builders (_account_env, gcloud_env, ...) return a full
    os.environ copy with a handful of keys overridden. Storing that whole
    copy in the control-plane DB would put the server's entire environment
    in a table AND pin the queued job to the environment of the process
    that queued it -- one deploy later, that is the stale one. The overlay
    is re-applied to whatever os.environ says at dispatch time.

    A key the builder *removed* is not represented; none of them remove.
    """
    if not env:
        return {}
    return {k: v for k, v in env.items() if os.environ.get(k) != v}


def _job_finished(account_id: int | None, label: str) -> None:
    """Free the slot, then give it to whoever is waiting.

    This is the only moment a slot reliably frees on this box, so it is the
    only place a dispatch is guaranteed to be tried. /api/queue also polls
    it, for the slots freed by the other process (api_server.py's migrate).
    """
    job_admission.release(account_id, label)
    try:
        job_queue.dispatch_one(core._queue_starter, job_queue.RUNNER_WEBUI)
    except Exception as exc:  # noqa: BLE001 - a bad queue must not wedge Job
        print(f"queue dispatch after {label!r} failed: {exc}", flush=True)


def _queue_starter(account_id: int | None, label: str,
                   payload: dict) -> tuple[bool, str]:
    """Start a job dispatch_one has already taken the slot for.

    No release on failure: dispatch_one owns the slot it took and frees it
    itself, and releasing here as well would free the NEXT job's slot.
    """
    env = dict(os.environ, **payload.get("env", {})) or None
    if any(("dms_migrate.py" in a or "ab_transfer.py" in a) for a in payload["argv"]):
        # Its console logins are not stored in the queue (job_queue.without_secrets): read them again now.
        env = dict(env or os.environ, **{k: v for k, v in core._dms_env(account_id).items()
                                         if job_queue.is_secret(k) and os.environ.get(k) != v})
    return core.get_job(account_id).start(
        label, list(payload["argv"]), env=env, cwd=payload.get("cwd") or None,
        on_finish=lambda rc: core._job_finished(account_id, label),
        retry=payload.get("retry"), reset_request_id=payload.get("reset_request_id"))


def launch_or_queue(account_id: int | None, label: str, argv: list[str],
                    env: dict | None = None, cwd: str | None = None,
                    requested_by: str = "",
                    retry: dict | None = None,
                    reset_request_id: str | None = None) -> tuple[str, str]:
    """Run it now if the box has room, otherwise stand it in line.

    Returns (state, message) where state is "started", "queued" or "error".
    Queued is a success: the caller's work was accepted, it just has not
    begun. Reporting it as an error is what the old 503 did.
    """
    if reset_request_id is not None and (
            not isinstance(reset_request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", reset_request_id)):
        return "error", "invalid reset request ID"
    admitted, why = job_admission.try_admit(account_id, label)
    if admitted:
        ok, msg = core.get_job(account_id).start(
            label, argv, env=env, cwd=cwd,
            on_finish=lambda rc: core._job_finished(account_id, label),
            retry=retry, reset_request_id=reset_request_id)
        if not ok:
            # Job.start() refused (e.g. this account's job is already
            # running) before ever spawning -- _drain(), and so on_finish,
            # never runs, and nothing else would free the slot just taken.
            job_admission.release(account_id, label)
            return "error", msg
        return "started", msg
    if why.startswith(job_admission.FINISHED):
        return "error", "Not started: " + why
    try:
        row = job_queue.enqueue(
            account_id, label,
            {"argv": list(argv), "env": core._env_overlay(env), "cwd": cwd or "",
             "retry": retry, "reset_request_id": reset_request_id},
            requested_by=requested_by, reason=why,
            runner=job_queue.RUNNER_WEBUI)
    except job_queue.QueueFull as exc:
        return "error", str(exc)
    return "queued", (f"the box is busy -- queued at position "
                      f"{row['position']}; it will start on its own")


def _not_ready(account_id, side: str) -> str | None:
    """Why a destructive action on this account's side must wait: an open watch_tenant_ready incident."""
    import oversight
    return oversight.tenant_not_ready(account_id, side)


def _subscription_ok(account_id: int | None) -> bool:
    """The manual v1 billing gate -- webui.py's side of
    api_server.py's require_active_subscription(). No _gated()-equivalent
    exists here to hook once (this is stdlib http.server, not FastAPI), so
    each of the two account-scoped POST handlers checks inline.

    account_id in (None, 1) exempt for the same reason as the FastAPI
    side: that's the operator's own SSH-tunnel/legacy path, not a client."""
    if account_id in (None, 1):
        return True
    account = accounts_auth.get_account(account_id)
    return bool(account) and bool(account["subscription_active"])


def _seed_ok(account_id: int | None) -> bool:
    """Whether this account may write fabricated data into a tenant.
    Opt-in per account (see control_plane_db.py's column default) --
    unlike subscription, which is opt-out. Same operator exemption as
    _subscription_ok: this tooling exists because the operator needed it
    for rehearsal in the first place."""
    if account_id in (None, 1):
        return True
    account = accounts_auth.get_account(account_id)
    return bool(account) and bool(account["seed_enabled"])
