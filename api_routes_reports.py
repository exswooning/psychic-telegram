"""Run reports (moved out of api_server.py by concern, 16 Dec 2026).

Handlers only: their helpers, request models and state stay in api_server and every one of its names is reached through `core`, so a test
that monkeypatches api_server still reaches them. Imported by api_server where this section was."""
from __future__ import annotations

import control_plane_db as cpdb
import os

import api_server as core

app = core.app


@app.get("/api/v2/reports")
async def run_reports(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """Saved reports, newest first: the account's own, or -- for a superadmin
    who has not named one -- every account's, each labelled with its accountId."""
    core.require_login(op)
    import run_report
    if op.is_superadmin and not account_id:
        return {"accountId": core._account_in_context(op) or 0, "scope": "all",
                "reports": await core._off_loop(run_report.list_all_reports), "error": ""}
    aid = core._reports_account(op, account_id)
    if not aid:
        return {"accountId": 0, "scope": "account", "reports": [], "error": "no account in context"}
    def _this_pair() -> list[dict]:
        # Only this account's CURRENT pair: a previous pair's reports (kept on disk) put
        # "latest FAIL" over a pair that had not run yet.
        from config import Settings
        st = Settings(account_id=aid)
        pair = ((st.source_domain or "").lower(), (st.target_domain or "").lower())
        if not all(pair):
            return run_report.list_reports(aid)
        return [r for r in run_report.list_reports(aid)
                if ((r.get("tenants") or {}).get("source") or "").lower() == pair[0]
                and ((r.get("tenants") or {}).get("target") or "").lower() == pair[1]]
    return {"accountId": aid, "scope": "account",
            "reports": await core._off_loop(_this_pair), "error": ""}


@app.post("/api/v2/reports/generate")
async def generate_run_report(body: core.GenerateReportRequest, op: core.Operator = core.Depends(core.operator)):
    """Build, judge and save a report from the ledger as it stands now.

    Read-only against the ledger (a migration may be writing to it), so it is
    safe to press mid-run: the report says what the ledger holds at this moment.
    """
    core.require_login(op)
    aid = core._reports_account(op, body.account_id)
    if not aid:
        raise core.HTTPException(400, "no account in context")
    if body.kind not in ("migration", "seed"):
        raise core.HTTPException(400, "kind must be migration or seed")

    def _go() -> dict:
        import run_report
        st = core._report_settings(aid)
        if body.kind == "seed":
            # No ledger: a seed's evidence is its own transcript.
            return run_report.generate(None, st, aid, kind="seed",
                                       transcript=core._job_log_lines(aid, ("seed",)))
        path = st.db_path
        if not path or not os.path.isfile(path):
            raise core.HTTPException(404, "this account has no migration ledger yet -- open its "
                                    "migration under Migrations and generate the report there")
        with cpdb.ro(path) as conn:
            d = core._ro_ledger(conn)
            # The account's latest finished migration, as the automatic report has it:
            # without it a report had no exit code or job timing, and "did the run
            # complete" (required) read unknown -- UNVERIFIED however clean the run.
            import run_watch
            last = next((r for r in run_watch.list_runs(aid, limit=5000)
                         if r["jobName"] in run_watch.MIGRATION_JOBS and r.get("finishedAt")), None)
            run = ({"returnCode": last["rc"], "startedAt": last["startedAt"],
                    "finishedAt": last["finishedAt"], "name": last["jobName"]} if last else None)
            return run_report.generate(d, st, aid, kind=body.kind, run=run,
                                       transcript=core._job_log_tail(aid))
    return await core._off_loop(_go)


@app.post("/api/v2/reports/tally")
async def start_tally(body: core.StartTally, op: core.Operator = core.Depends(core.operator)):
    """Run the tally as a job. It reads both tenants' APIs for every mapped
    user, so it takes a slot like a migration does, and queues if the box is
    full -- a tally beside a migration would halve both."""
    account_id = core._resolve_account(body, op)
    argv = [core.PY, "main.py"] + core._account_argv(account_id) + ["tally", "--sample-users", str(body.sample_users)]
    if body.counts_only:
        argv.append("--counts-only")
    for u in body.users:
        argv += ["--user", u]
    target = ",".join(body.users) if body.users else "ALL"
    return await core._gated(op, "report.tally", body, target,
                        lambda: core._run_admitted(argv, account_id, "tally"))


@app.get("/api/v2/reports/{run_id}")
async def run_report_json(run_id: str, account_id: int | None = None,
                          op: core.Operator = core.Depends(core.operator)):
    """One saved run report, as JSON."""
    core.require_login(op)
    aid, rr, _ = core._report_or_404(op, account_id, run_id)
    rep = await core._off_loop(rr.load_report, aid, run_id)
    if rep is None:
        raise core.HTTPException(404, "no such report")
    return rep


@app.get("/api/v2/reports/{run_id}/pdf")
async def run_report_pdf(run_id: str, audience: str = "human", account_id: int | None = None,
                         op: core.Operator = core.Depends(core.operator)):
    """The report as a PDF, for a person (`human`) or for Claude Code (`claude`)."""
    core.require_login(op)
    if audience not in ("human", "claude"):
        raise core.HTTPException(400, "audience must be human or claude")
    aid = core._reports_account(op, account_id)
    import run_report
    try:
        path = run_report.report_file(aid, run_id, f"{audience}.pdf")
    except ValueError:
        raise core.HTTPException(404, "no such report")
    if not os.path.isfile(path):
        raise core.HTTPException(404, "that report has no PDF (regenerate it)")
    return core.FileResponse(path, media_type="application/pdf",
                        filename=f"{run_id}-{audience}.pdf", content_disposition_type="attachment")
