"""Multi-node claims (moved out of api_server.py by concern, 16 Dec 2026).

Handlers only: their helpers, request models and state stay in api_server and every one of its names is reached through `core`, so a test
that monkeypatches api_server still reaches them. Imported by api_server where this section was."""
from __future__ import annotations

import accounts_auth
import control_plane_db as cpdb
import job_admission
import logging
import os
import threading
import user_claims as user_claims_mod

import api_server as core

app = core.app


@app.post("/api/v2/claims/acquire")
async def claims_acquire(body: core.ClaimBody, _: None = core.Depends(core.node_auth)):
    """A node asks to migrate one user (multi-node runs): granted with a lease, or refused with the reason."""
    def _do() -> dict:
        claimed, reason = user_claims_mod._local_acquire(
            body.accountId, body.sourceUser, node=body.nodeId,
            services=body.services, lease_seconds=body.leaseSeconds,
            force=body.force)
        return {"claimed": claimed, "reason": reason}
    return await core._off_loop(_do)


@app.post("/api/v2/claims/renew")
async def claims_renew(body: core.ClaimBody, _: None = core.Depends(core.node_auth)):
    """A node extends its lease on a user it is migrating."""
    def _do() -> dict:
        return {"renewed": user_claims_mod._local_renew(
            body.accountId, body.sourceUser, node=body.nodeId,
            lease_seconds=body.leaseSeconds)}
    return await core._off_loop(_do)


@app.post("/api/v2/claims/finish")
async def claims_finish(body: core.ClaimBody, _: None = core.Depends(core.node_auth)):
    """A node reports a user done or failed, which ends its claim."""
    def _do() -> dict:
        user_claims_mod._local_finish(
            body.accountId, body.sourceUser, node=body.nodeId,
            status=body.status, detail=body.detail)
        return {"ok": True}
    return await core._off_loop(_do)


@app.post("/api/v2/claims/release")
async def claims_release(body: core.ClaimBody, _: None = core.Depends(core.node_auth)):
    """A node gives a user back unfinished, so another node may take it."""
    def _do() -> dict:
        user_claims_mod._local_release(
            body.accountId, body.sourceUser, node=body.nodeId)
        return {"ok": True}
    return await core._off_loop(_do)


@app.get("/api/v2/sharing")
async def sharing(account_id: int | None = None, kind: str | None = None, q: str = "",
                  limit: int = 200, offset: int = 0, format: str = "json",
                  op: core.Operator = core.Depends(core.operator)):
    """Every sharing grant the migration made for this account: inside the organisation, outside
    it, or anyone with the link -- totals, the outside people and domains ranked by files, and a
    page of grants (or all of them as CSV). The ledger only; no Google call."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)
    if kind is not None and kind not in ("external", "public", "internal", "domain"):
        raise core.HTTPException(400, "kind must be external, public, internal or domain")
    limit = max(1, min(int(limit), 1000))

    def _read():
        import sharing_report
        own = [(accounts_auth.get_tenant_config(aid, side) or {}).get("domain") for side in ("source", "target")]
        path = core._ledger_path(aid)
        if not os.path.isfile(path):
            return None
        with cpdb.ro(path) as conn:
            if format == "csv":
                return sharing_report.to_csv(conn, own, kind=kind, q=q)
            return {"accountId": aid, "domains": [d for d in own if d],
                    **sharing_report.report(conn, own, kind=kind, q=q, limit=limit, offset=max(0, int(offset)))}
    data = await core._off_loop(_read)
    if data is None:
        raise core.HTTPException(404, "this migration has no ledger yet")
    if format == "csv":
        return core.PlainTextResponse(data, media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="sharing-{aid}-{kind or "all"}.csv"'})
    return data


@app.get("/api/v2/migration-map")
async def migration_map_view(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """Who is in the move, what each person brings, what is shared and through whom, and what waits on whom
    (migration_map.py). The ledger and the sign-in folder only; no Google call."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)

    def _read():
        import migration_map
        from config import Settings
        s = Settings(account_id=aid)
        path = core._ledger_path(aid)
        if not os.path.isfile(path):
            return None
        with cpdb.ro(path) as conn:
            return {"accountId": aid, **migration_map.build(conn, s.source_domain, s.source_auth == "user",
                                                            s.user_token_dir)}
    data = await core._off_loop(_read)
    if data is None:
        raise core.HTTPException(404, "this migration has no ledger yet")
    return data


@app.get("/api/v2/mail-links")
async def mail_links(account_id: int | None = None, status: str | None = None, q: str = "",
                     limit: int = 200, offset: int = 0, format: str = "json",
                     op: core.Operator = core.Depends(core.operator)):
    """Drive links in this account's mail that could not be repointed (no copy on the target), with
    what the source answers for each file -- the list behind the scan's "N links answer 404" count.
    Written by mail_dead_links.py; read from the ledger only."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)
    if status is not None and status not in ("NOT_FOUND", "NO_ACCESS", "OUTSIDE", "NOT_MIGRATED", "OTHER"):
        raise core.HTTPException(400, "status must be NOT_FOUND, NO_ACCESS, OUTSIDE, NOT_MIGRATED or OTHER")
    limit = max(1, min(int(limit), 1000))

    def _read():
        import csv
        import io
        import mail_dead_links
        path = core._ledger_path(aid)
        if not os.path.isfile(path):
            return None
        with cpdb.ro(path) as conn:
            if format != "csv":
                return {"accountId": aid, **mail_dead_links.report(conn, status=status, q=q, limit=limit,
                                                                    offset=max(0, int(offset)))}
            out = io.StringIO()
            w = csv.writer(out)
            w.writerow(["user", "status", "emails", "fileId", "detail", "exampleMessage", "sourceUrl"])
            for r in mail_dead_links.report(conn, status=status, q=q, limit=10 ** 9)["links"]:
                w.writerow([r["user"], r["status"], r["emails"], r["fileId"], r["detail"],
                            r["exampleMessage"], r["sourceUrl"]])
            return out.getvalue()
    data = await core._off_loop(_read)
    if data is None:
        raise core.HTTPException(404, "this migration has no ledger yet")
    if format == "csv":
        return core.PlainTextResponse(data, media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="mail-links-{aid}.csv"'})
    return data


@app.get("/api/v2/owed-grants")
async def owed_grants(op: core.Operator = core.Depends(core.operator)):
    """Shares waiting for a colleague's target account, per migration this caller may
    see -- for the header's notifications. A run for a few users shares their files
    with colleagues who are not on the target yet; those shares are owed, and
    repair.reapply_owed_grants grants them once the colleagues are migrated."""
    core.require_login(op)

    def _read() -> dict:
        import lifecycle
        from config import OWED_GRANT
        accounts = (accounts_auth.list_accounts() if op.is_superadmin
                    else [a for a in [accounts_auth.get_account(op.account_id)] if a])
        out = []
        for acct in accounts:
            aid = acct["id"]
            if lifecycle.state(aid).get("approved_at"):
                continue        # finished: its own page still lists them, nobody is called to do them any more
            domain = ((accounts_auth.get_tenant_config(aid, "target") or {}).get("domain") or "").lower()
            try:
                path = core._ledger_path(aid)
            except (ValueError, KeyError, OSError):
                continue
            if not domain or not os.path.isfile(path):
                continue
            try:
                with cpdb.ro(path) as conn:
                    rows = conn.execute(
                        "SELECT item_id FROM audit_log WHERE status IN (?,?) AND item_type='acl'",
                        (OWED_GRANT, "SKIPPED_GRANTEE_NOT_ON_GOOGLE")).fetchall()
                    stuck, named = core._uncopyable(conn, limit=3)
            except Exception:      # noqa: BLE001 - a ledger without the table owes nothing
                logging.getLogger(core.__name__).debug("ignored an error", exc_info=True)
                continue
            who = [r["item_id"].partition(":")[2].lower() for r in rows]
            who = [w for w in who if w.endswith("@" + domain)]
            if who or stuck:
                out.append({"accountId": aid,
                            "accountName": acct.get("name") or acct.get("email") or f"#{aid}",
                            "targetDomain": domain,
                            "shares": len(who), "colleagues": len(set(who)),
                            "examples": sorted(set(who))[:3],
                            # Files no Google API can copy: recreated by hand, so the
                            # header says so rather than leaving it to a skip count.
                            "uncopyable": stuck,
                            "uncopyableExamples": [x["name"] or x["sourceId"] for x in named]})
        return {"migrations": out}

    return await core._off_loop(_read)


@app.get("/api/v2/migrations")
async def list_migrations(op: core.Operator = core.Depends(core.operator)):
    """Every tenant pair this caller may see, with live progress.

    One row per ACCOUNT, because that is what a tenant pair is here: an
    account owns exactly one source and one target. A superadmin sees all of
    them, which is the whole point of running several at once; anyone else
    sees their own and nothing about anybody else's.
    """
    core.require_login(op)
    import lifecycle

    def _read() -> dict:
        accounts = core._open_accounts(op)
        with cpdb.ro() as c:      # when each one ran: a past client is found by its dates (lesson 195)
            ran = {r[0]: (r[1], r[2]) for r in c.execute(
                "SELECT account_id, min(at), max(at) FROM run_events WHERE job_name IN ('migrate', 'delta', 'dms', 'mirror') "
                "GROUP BY account_id")}

        active = {}
        for row in job_admission.list_active():
            active.setdefault(row.get("account_id"), []).append(row)

        out = []
        for acct in accounts:
            aid = acct["id"]
            src = accounts_auth.get_tenant_config(aid, "source") or {}
            tgt = accounts_auth.get_tenant_config(aid, "target") or {}
            if not src.get("domain") and not tgt.get("domain") and acct.get("owner_id") is None:
                # A login that has never set up a tenant is not a migration (one it
                # opened for a migration is, before anything is set up in it).
                continue
            jobs = active.get(aid, [])
            life = lifecycle.state(aid)
            first, last = ran.get(aid, (None, None))
            out.append({
                "accountId": aid,
                "accountName": "" if acct.get("is_superadmin") else accounts_auth.client_name(acct) or acct.get("email") or f"#{aid}",
                "ownerId": acct.get("owner_id"),
                "sourceDomain": src.get("domain") or "",
                "targetDomain": tgt.get("domain") or "",
                "running": bool(jobs),
                "jobs": [j.get("job_name") for j in jobs],
                "progress": core._migration_progress(aid),
                "approvedAt": life.get("approved_at"),
                "firstRunAt": first, "lastRunAt": last,
                # Until when Bitport can still open this client's Workspaces, or since when it can't.
                "accessEndsAt": life.get("teardown_due_at"), "accessRemovedAt": life.get("torn_down_at"),
            })
        return {"migrations": out,
                "maxConcurrent": job_admission.MAX_CONCURRENT_TENANT_JOBS,
                "activeTotal": len(job_admission.list_active())}

    return await core._off_loop(_read)


@app.get("/api/v2/tests")
async def test_report_latest(op: core.Operator = core.Depends(core.operator)):
    """The last suite run: totals, per-file breakdown, and what failed.

    Operator-only. The report names source files and carries assertion text
    from a private codebase, which is not something a tenant's own account
    should be able to read.
    """
    core.require_login(op)
    if not op.is_superadmin:
        raise core.HTTPException(403, "the test report is operator-only")

    def _read() -> dict:
        import test_report
        report = test_report.load()
        if report is None:
            return {"ok": False, "neverRun": True,
                    "detail": "the suite has not been run on this host yet"}
        report["neverRun"] = False
        # job_name, not name -- see the metrics endpoint. This reported a
        # live test run as finished for as long as it ran.
        report["running"] = bool([j for j in job_admission.list_active()
                                  if j.get("job_name") == "tests"])
        return report

    return await core._off_loop(_read)


@app.post("/api/v2/tests/run")
async def test_report_run(body: core.WriteAction, op: core.Operator = core.Depends(core.operator)):
    """Kick off a suite run in the background.

    Not awaited: the suite takes about three minutes, which is longer than
    any sensible request timeout, and a page that hangs for three minutes
    reads as broken rather than busy. The GET above reports progress.
    """
    core.require_login(op)
    if not op.is_superadmin:
        raise core.HTTPException(403, "the test report is operator-only")
    if not body.reason.strip():
        raise core.HTTPException(400, "a reason is required")

    # job_name, not name: this guard never fired, so a second suite could be
    # launched on top of one already running.
    if [j for j in job_admission.list_active()
            if j.get("job_name") == "tests"]:
        return {"ok": False, "detail": "a test run is already in progress"}

    def _go() -> None:
        try:
            import test_report
            test_report.run()
        except Exception as exc:      # noqa: BLE001 - never kill the server
            core.log.warning("test run failed: %s", exc)

    await core._off_loop(cpdb.begin_action, op.name, op.role, "tests.run",
                    body.reason, "suite", body.model_dump(), None,
                    op.account_id)
    threading.Thread(target=_go, name="test-run", daemon=True).start()
    return {"ok": True, "detail": "test run started; it takes about 3 minutes"}


@app.get("/api/v2/repair/{account_id}")
async def repair_survey(account_id: int, op: core.Operator = core.Depends(core.operator)):
    """What the failure count is actually made of, and what can be fixed."""
    core.require_login(op)
    core._require_account_access(account_id, op)

    def _read() -> dict:
        from config import Settings
        out = {"accountId": account_id, "total": 0, "families": [],
               "unclassified": 0, "error": ""}
        try:
            path = Settings(account_id=account_id).db_path
        except (ValueError, KeyError, OSError) as exc:
            out["error"] = str(exc)[:200]
            return out
        if not path or not os.path.isfile(path):
            out["error"] = "this account has no migration ledger yet"
            return out
        with cpdb.ro(path) as conn:
            d = core._ro_ledger(conn)
            return core._repair_payload(d, account_id)

    return await core._off_loop(_read)


@app.post("/api/v2/repair/{account_id}")
async def repair_apply(account_id: int, body: core.WriteAction,
                       op: core.Operator = core.Depends(core.operator)):
    """Fix what can be fixed without guessing.

    Backgrounded: the ACL reconcile is one list call per affected file and
    takes minutes on a large ledger, which is longer than any request should
    hold open.
    """
    core.require_login(op)
    core._require_account_access(account_id, op)
    if [j for j in job_admission.list_active()
            if j.get("account_id") == account_id]:
        return {"ok": False,
                "detail": "a migration is running on this tenant; repair runs "
                          "automatically when it finishes"}
    ok, detail = await core._off_loop(core._start_repair, account_id, body.reason,
                                 actor=op.name, role=op.role)
    return {"ok": ok, "detail": detail}
