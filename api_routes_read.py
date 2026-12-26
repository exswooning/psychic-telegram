"""Read endpoints (moved out of api_server.py by concern, 16 Dec 2026).

Handlers only: their helpers, request models and state stay in api_server and every one of its names is reached through `core`, so a test
that monkeypatches api_server still reaches them. Imported by api_server where this section was."""
from __future__ import annotations

import accounts_auth
import control_plane_db as cpdb
import job_admission
import simple_status

import api_server as core

app = core.app


@app.get("/api/v2/fleet")
async def get_fleet(op: core.Operator = core.Depends(core.operator)):
    """Every migration node and its last heartbeat."""
    core.require_reader(op)
    return await core._off_loop(cpdb.fleet)


@app.get("/api/v2/active-jobs")
async def get_active_jobs(op: core.Operator = core.Depends(core.operator)):
    """Every job_admission.py admission right now, across every account --
    the account-scoped views (webui.py's per-account Job, full_setup_status's
    ps scan) each only ever show the calling account's own job, so a
    capacity refusal caused by a DIFFERENT account's run was invisible to
    everyone else. This is the one place that actually knows."""
    core.require_reader(op)
    rows = await core._off_loop(job_admission.list_active)
    # A Repair is a thread in this process, not an admitted job, so it was on no
    # list at all (live, 2026-10-23: "where is the running job?"). Listed with its
    # current step and no pid: a Stop would signal this server, never the repair.
    for aid, prog in list(core._REPAIR_PROGRESS.items()):
        t = core._REPAIR_THREADS.get(aid)
        if t is not None and t.is_alive():
            rows = list(rows) + [{"account_id": aid, "job_name": "repair", "pid": None,
                                  "started_at": prog.get("startedAt"), "progress": dict(prog)}]
    if op.login_id is not None and not op.is_superadmin:      # a signed-in client; the operator's own token is not one
        # A capacity refusal caused by someone else's run still has to be explainable, so the row stays;
        # its pid and its step (which names users and files of that tenant) do not.
        mine = {op.account_id, op.login_id, *accounts_auth.owned_migrations(op.login_id)} - {None}
        rows = [r if r.get("account_id") in mine else
                {k: v for k, v in r.items() if k not in ("pid", "progress")} for r in rows]
    return rows


@app.get("/api/v2/simple")
async def simple_status_json(op: core.Operator = core.Depends(core.operator)):
    """Everything the /simple page shows, from local data only, cached 15 s per account."""
    core.require_reader(op)
    if op.is_superadmin or op.login_id is None:      # login_id None: the operator's own token path
        ids = None
    else:
        ids = {op.login_id, *accounts_auth.owned_migrations(op.login_id)}
    return await core._off_loop(simple_status.summary, ids)


@app.get("/simple")
@app.get("/api/v2/simple/page")   # reaches the API through the existing /api/v2 proxy rule; /simple needs Caddy's new line
async def simple_status_page(op: core.Operator = core.Depends(core.operator)):
    """Same gate as the JSON it fetches: a signed-in session (the cookie rides a plain navigation)."""
    core.require_reader(op)
    return core.HTMLResponse(simple_status.PAGE)


@app.get("/api/v2/users")
async def get_users(op: core.Operator = core.Depends(core.operator)):
    """Per-user progress from this account's ledger."""
    core.require_reader(op)
    ledger = core._ledger_for(op)
    if ledger is None:
        return []
    return await core._off_loop(cpdb.user_progress, ledger)


@app.get("/api/v2/failures")
async def get_failures(limit: int = 200, source_user: str | None = None,
                       op: core.Operator = core.Depends(core.operator)):
    """Recent failed items from the ledger, newest first, optionally for one user."""
    core.require_reader(op)
    ledger = core._ledger_for(op)
    if ledger is None:
        return []
    return await core._off_loop(cpdb.failure_feed, limit, source_user, ledger)


@app.get("/api/v2/forensics/{source_user}/{item_id}")
async def get_forensics(source_user: str, item_id: str,
                        op: core.Operator = core.Depends(core.operator)):
    """Everything the ledger knows about one item: its attempts, errors and mapping."""
    core.require_reader(op)
    ledger = core._ledger_for(op)
    if ledger is None:
        return {}
    return await core._off_loop(cpdb.forensic_detail, source_user, item_id,
                           ledger)


@app.get("/api/v2/public-shares")
async def get_public_shares(tenant: str = "target",
                            op: core.Operator = core.Depends(core.operator)):
    """Files still shared publicly (anyone with the link) on one tenant."""
    core.require_reader(op)
    return await core._off_loop(cpdb.open_public_shares, tenant)


@app.get("/api/v2/actions")
async def get_actions(limit: int = 100,
                      op: core.Operator = core.Depends(core.operator)):
    """The recent operator actions, from the audit log."""
    core.require_reader(op)
    return await core._off_loop(cpdb.recent_actions, limit)


@app.get("/api/v2/whoami")
async def whoami(op: core.Operator = core.Depends(core.operator)):
    """The caller as the API sees them: login, account and role."""
    return op
