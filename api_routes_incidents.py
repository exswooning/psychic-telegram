"""Incidents and what follows them (moved out of api_server.py by concern, 16 Dec 2026).

Handlers only: their helpers, request models and state stay in api_server and every one of its names is reached through `core`, so a test
that monkeypatches api_server still reaches them. Imported by api_server where this section was."""
from __future__ import annotations

import accounts_auth
import control_plane_db as cpdb
import datetime as _dt
import job_admission
import join_codes
import json
import logging
import os
import re
import shutil
import socket
import time
import user_claims as user_claims_mod

import api_server as core

app = core.app


@app.get("/api/v2/incidents")
async def run_incidents(status: str | None = None, op: core.Operator = core.Depends(core.operator)):
    """Open problems, newest first. An ordinary account sees its own; a
    superadmin sees everyone's."""
    core.require_login(op)
    import run_watch
    if not op.is_superadmin and not op.account_id:
        return {"incidents": []}
    account = None if op.is_superadmin else op.account_id
    return {"incidents": await core._off_loop(run_watch.list_incidents, status or None, account)}


@app.get("/api/v2/incidents/{incident_id}/brief")
async def run_incident_brief(incident_id: int, op: core.Operator = core.Depends(core.operator)):
    """The hand-off, as plain text: paste it into Claude Code as it is."""
    core.require_login(op)
    import run_watch
    core._incident_for(op, incident_id)
    text = await core._off_loop(run_watch.read_brief, incident_id)
    if text is None:
        raise core.HTTPException(404, "this incident has no brief")
    return core.PlainTextResponse(text)


@app.post("/api/v2/incidents/{incident_id}/status")
async def set_run_incident_status(incident_id: int, body: core.IncidentStatusRequest,
                                  op: core.Operator = core.Depends(core.operator)):
    """Mark an incident open, acknowledged or resolved, with a note."""
    core.require_login(op)
    import run_watch
    core._incident_for(op, incident_id)
    if body.status not in ("open", "acknowledged", "resolved"):
        raise core.HTTPException(400, "status must be open, acknowledged or resolved")
    await core._off_loop(run_watch.set_status, incident_id, body.status, body.note[:500])
    return {"ok": True}


@app.get("/api/v2/metrics")
async def metrics_for_me(history: int = 60, users: str = "", since: str = "",
                         op: core.Operator = core.Depends(core.operator)):
    """Metrics without having to name an account.

    The page is reached from the sidebar, where there is no migration in
    context. A tenant has exactly one account; an operator gets whichever
    migration is actually running, falling back to their own, because the
    running one is what a sidebar click means when anything is running.
    """
    core.require_login(op)
    # job_name, not name: list_active has never returned a "name" key, so
    # the original check matched nothing and a superadmin silently got their
    # own empty account -- the Performance page read "no metrics recorded
    # yet" throughout a live run. Shared with the other sidebar pages now.
    account_id = core._account_in_context(op)
    if not account_id:
        return {"accountId": 0, "latest": None, "operations": [],
                "limiters": {}, "history": [],
                "error": "no account in context and no migration running"}
    return await core.migration_metrics(account_id, history=history, users=users, since=since, op=op)


@app.get("/api/v2/metrics/{account_id}/runs")
async def metrics_runs(account_id: int, op: core.Operator = core.Depends(core.operator)):
    """Each run's kept numbers (run_metric_summary), newest first, labelled with
    the domains it ran between -- the Metrics page's run cards."""
    core.require_login(op)
    core._require_account_access(account_id, op)

    def _read() -> list[dict]:
        path = core._account_db_path(account_id)
        if not path or not os.path.isfile(path):
            return []
        from db import MigrationDB
        db = MigrationDB(path)
        try:
            return db.run_summaries()
        finally:
            db.close()
    return {"accountId": account_id, "runs": await core._off_loop(_read)}


@app.get("/api/v2/metrics/{account_id}")
async def migration_metrics(account_id: int, history: int = 60, users: str = "",
                            since: str = "", op: core.Operator = core.Depends(core.operator)):
    """Per-operation latency, throughput and limiter state for one tenant.

    Read from the ledger, not from this process. Metrics are recorded by the
    migrating process; api_server issues no Drive calls, so its own
    METRICS.snapshot() is an empty reservoir -- which webui_spa was
    nonetheless rendering as the run's performance.
    """
    core.require_login(op)
    core._require_account_access(account_id, op)
    # A run's own scope: its users, since it started. Without them every figure is
    # the whole ledger -- every run, every user -- which a one-user run's detail
    # showed as its own (1.6M items "expected", other users' shares and mail).
    run_users = [u.strip().lower() for u in users.split(",") if u.strip()]
    run_since = since.strip() or "0000"

    def _read() -> dict:
        # Settings(account_id=...).db_path, matching every other endpoint
        # that opens a tenant ledger. An invented accounts_auth helper here
        # imported fine, type-checked fine, and 500'd on the first real
        # request -- module attributes resolve at call time, so nothing short
        # of calling it would have said so.
        from config import Settings
        out = {"accountId": account_id, "latest": None, "history": [],
               "operations": [], "limiters": {}, "error": ""}
        try:
            path = Settings(account_id=account_id).db_path
        except (ValueError, KeyError, OSError) as exc:
            # Deliberately NOT `except Exception`.
            #
            # Settings raises ValueError for an account with no
            # tenant_configs rows, which is a state to explain on the page
            # rather than a server error. But a broad except here also
            # swallows AttributeError and NameError -- and this endpoint
            # shipped calling an accounts_auth helper that does not exist,
            # which a broad except would have rendered as a tidy "error"
            # string forever instead of the 500 that got it fixed within the
            # hour. The test written to catch that bug passed with it
            # reintroduced, which is how this was noticed.
            out["error"] = str(exc)[:200]
            return out
        if not path or not os.path.isfile(path):
            out["error"] = "this account has no migration ledger yet"
            return out
        try:
            with cpdb.ro(path) as conn:
                rows = conn.execute(
                    "SELECT recorded_at, payload FROM run_metrics "
                    "ORDER BY id DESC LIMIT ?",
                    (max(1, min(int(history), 240)),)).fetchall()
        except Exception as exc:      # noqa: BLE001
            out["error"] = f"no metrics recorded yet ({str(exc)[:120]})"
            return out
        samples = []
        for r in rows:
            try:
                payload = json.loads(r["payload"])
            except ValueError:
                continue
            payload["recordedAt"] = r["recorded_at"]
            samples.append(payload)
        if not samples:
            out["error"] = ("no metrics recorded yet -- they are written "
                            "every 15s while a migration runs")
            return out
        samples = core._this_run(samples)

        from migration_progress import reporting_process
        latest = reporting_process(samples)
        out["metricsScope"] = "busiest fresh reporting process; item totals include all processes"
        out["latest"] = {
            "recordedAt": latest.get("recordedAt"),
            "elapsedSec": latest.get("elapsed_sec", 0),
            "calls": latest.get("calls", 0),
            "workers": latest.get("workers", 0),
            "requestsPerSec": latest.get("requests_per_sec", 0),
            "requestsPerSecPerWorker": latest.get(
                "requests_per_sec_per_worker", 0),
            "p50": latest.get("p50", 0),
            "p95": latest.get("p95", 0),
            "p99": latest.get("p99", 0),
            "retries": latest.get("retries", 0),
            "failures": latest.get("failures", 0),
        }
        # Per-operation, slowest first: which call is costing the run is the
        # question this page exists to answer, and an alphabetical list of
        # fourteen labels does not answer it.
        per_label = latest.get("by_label") or {}
        out["operations"] = sorted(
            [{"label": k, **v} for k, v in per_label.items()],
            key=lambda o: -(o.get("p95") or 0))
        out["limiters"] = latest.get("limiters") or {}
        out["inheritedAcls"] = latest.get("inheritedAcls") or {}

        # Everything else the tool measures. The API-latency snapshot above
        # is one family of metric; a page called "Metrics" that showed only
        # that would be hiding volume, transfer and capacity, which are the
        # numbers most people actually came to read.
        try:
            with cpdb.ro(path) as conn:
                # Not `FROM audit_counts`, for two measured reasons.
                #
                # Speed: that view groups by source_user as well, so this
                # consumer -- which does not want a per-user breakdown --
                # pays for a 1.27M-row intermediate grouping and then
                # re-aggregates it. Measured on a real ledger: 4.17s via the
                # view, 0.18s this way, byte-identical output. 4s per poll is
                # what made this page refresh on a 10s timer instead of
                # live.
                #
                # Availability: a VIEW only appears when something opens the
                # ledger READ-WRITE, and this server reads read-only. Account
                # 66 had 1,270,474 audit rows and no audit_counts view, so
                # the query threw "no such table", the except below swallowed
                # it into volumeError, and the Metrics page showed an empty
                # volume table -- every metric recorded, none displayed.
                # Reading the base tables cannot go missing that way.
                #
                # audit_rollup is still unioned in: pruned users' counts live
                # only there, and dropping it would report a finished user as
                # having migrated nothing.
                qs = ",".join("?" * len(run_users))
                scoped = (f" AND source_user IN ({qs}) AND timestamp >= ?" if run_users else "")
                scope_args = (*run_users, run_since) if run_users else ()
                # Service-level notes (item_type drive/gmail/...: "this user failed
                # to start, later migrated") are not items; as an item type they drew
                # a whole bar of "skipped" labelled drive.
                not_items = "('drive','gmail','chat','contacts','tasks')"
                out["volume"] = [
                    {"itemType": r["item_type"], "status": r["status"],
                     "count": r["n"]}
                    for r in (conn.execute(
                        "SELECT item_type, status, COUNT(*) n FROM audit_log "
                        f"WHERE item_type NOT IN {not_items}{scoped} "
                        "GROUP BY item_type, status ORDER BY n DESC", scope_args)
                        if run_users else conn.execute(
                        "SELECT item_type, status, SUM(n) n FROM ("
                        "  SELECT item_type, status, COUNT(*) n FROM audit_log"
                        "   GROUP BY item_type, status"
                        "  UNION ALL"
                        "  SELECT item_type, status, n FROM audit_rollup"
                        f") WHERE item_type NOT IN {not_items} "
                        "GROUP BY item_type, status ORDER BY n DESC"))]
                # audit_log OUTLIVES id_mapping: wipe_target clears the
                # mappings and deliberately keeps the history, so this table
                # accumulates every generation this ledger has ever seen
                # while id_mapping holds only the current one. Live that is
                # 400 distinct source_users against 200 in identity_map, and
                # the two numbers for "messages migrated" came out 42x apart
                # -- 353,041 here beside 8,360 on the Final Report, which
                # counts only mapped users. Both were right and neither said
                # which question it was answering, so the pair read as
                # corruption.
                #
                # Counted here rather than explained in a tooltip: a UI can
                # only label the difference if the payload states it.
                orphan = conn.execute(
                    "SELECT COUNT(*) n FROM audit_log a WHERE NOT EXISTS ("
                    "  SELECT 1 FROM identity_map m"
                    "   WHERE m.source_email = a.source_user)").fetchone()
                out["volumeScope"] = {
                    "counts": (f"this run: {len(run_users)} user(s) since {run_since}" if run_users
                               else "every generation recorded in this ledger"),
                    "unmappedRows": orphan["n"] if orphan else 0,
                    "note": ("rows whose source user is no longer in "
                             "identity_map -- earlier tenant generations kept "
                             "on purpose by a target wipe"),
                }
                # Throughput the ledger can answer even when nothing is
                # running. `history` above is API latency written by the
                # migrating process, so it freezes the moment a run ends and
                # a finished migration shows a snapshot forever. These come
                # from the audit rows themselves, so they stay true.
                #
                # Cached: the by-day grouping is a full scan of audit_log
                # (1.83s over 1.27M rows here) and this endpoint is polled.
                # Daily buckets change slowly by definition, so a minute of
                # staleness costs nothing and a scan per poll costs a lot.
                out["throughput"] = core._THROUGHPUT_CACHE.get(
                    ("throughput", account_id),
                    lambda: core._throughput(conn))
                out["mappings"] = [
                    {"type": r["type"], "count": r["n"]}
                    for r in conn.execute(
                        "SELECT type, COUNT(*) n FROM id_mapping "
                        + (f"WHERE source_user IN ({qs}) " if run_users else "")
                        + "GROUP BY type ORDER BY n DESC", tuple(run_users))]
                if run_users:
                    # The expected total is these users' discovery, done is what
                    # they have reached -- not the account's.
                    # Each user's latest scan only, as _throughput does: a rescan is a
                    # second row, and summing both doubled the expected total.
                    exp = conn.execute(
                        "SELECT COALESCE(SUM(COALESCE(d.file_count,0) + COALESCE(d.folder_count,0) "
                        "+ COALESCE(d.messages_total,0)),0) n, COALESCE(SUM(d.total_bytes),0) b "
                        "FROM discovery d JOIN (SELECT source_user, MAX(scanned_at) ts FROM discovery "
                        f"WHERE source_user IN ({qs}) GROUP BY source_user) x "
                        "ON d.source_user=x.source_user AND d.scanned_at=x.ts",
                        tuple(run_users)).fetchone()
                    reached = conn.execute(
                        "SELECT COUNT(*) n FROM audit_log WHERE item_type IN ('file','folder','message') "
                        f"AND (status='SUCCESS' OR status LIKE 'SKIPPED%') AND source_user IN ({qs})",
                        tuple(run_users)).fetchone()["n"]
                    moved = conn.execute(
                        "SELECT COALESCE(SUM(bytes_moved),0) b FROM audit_log "
                        f"WHERE source_user IN ({qs})", tuple(run_users)).fetchone()["b"]
                    out["throughput"] = {**(out.get("throughput") or {}),
                                         "expectedItems": exp["n"],
                                         "remainingItems": max(0, exp["n"] - reached),
                                         "bytesMovedTotal": moved, "expectedBytes": exp["b"],
                                         "remainingBytes": max(0, exp["b"] - moved) if exp["b"] else 0}
                out["movement"] = core._movement(conn, account_id, run_users, qs)
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='mail_count_checks'").fetchone():
                    counts = conn.execute("SELECT report FROM mail_count_checks ORDER BY checked_at DESC LIMIT 1").fetchone()
                    if counts:
                        out["mailCountCheck"] = json.loads(counts[0])
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='mail_link_scans'").fetchone():
                    # The latest scan per user: search-first or exhaustive, what it read.
                    out["mailLinkScans"] = [{"source": r[0], **json.loads(r[1])} for r in conn.execute(
                        "SELECT source_user, report FROM mail_link_scans s WHERE started_at = "
                        "(SELECT MAX(started_at) FROM mail_link_scans WHERE source_user=s.source_user) "
                        "ORDER BY source_user").fetchall()]
                # Same grouped-by-cause failures the Migrations detail page already shows
                # as a table (see _migration_detail, same query) -- reused here for the
                # Metrics page's pie chart, so both name the same causes the same way and
                # neither invents its own idea of what a "cause" is. Corpus-scoped for the
                # same reason as itemsFailed there: a previous run's deleted users must not
                # count against this one.
                out["failures"] = core._group_failures(conn.execute(
                    "SELECT item_type, error_message, source_user, "
                    "       COUNT(*) AS n "
                    "FROM audit_log a WHERE a.status LIKE 'FAILED%' "
                    "AND EXISTS (SELECT 1 FROM identity_map m "
                    "            WHERE m.source_email = a.source_user) "
                    + (f"AND a.source_user IN ({qs}) AND a.timestamp >= ? " if run_users else "")
                    + "GROUP BY item_type, error_message, source_user "
                    "LIMIT 200000", scope_args))
                row = conn.execute(
                    "SELECT COALESCE(SUM(bytes_sent),0) b FROM upload_ledger "
                    "WHERE day_utc >= strftime('%Y-%m-%dT%H', 'now', '-24 hours')").fetchone()
                out["transfer"] = {
                    "bytesToday": row["b"] if row else 0,
                    # The daily cap is Google's, per target account, and the
                    # guard that enforces it is the reason a run can stop
                    # mid-way for a reason unrelated to anything failing.
                    "dailyCapBytes": 750 * 1024 ** 3,
                }
        except Exception as exc:      # noqa: BLE001 - a partial page beats none
            out["volumeError"] = str(exc)[:160]

        try:
            import resources as _res
            r = _res.probe()
            rec = _res.recommend(r)
            out["host"] = {
                "cores": r.cpu_logical,
                "ramTotalGb": round(r.ram_total_gb, 1),
                "ramUsableGb": round(r.ram_usable_gb, 1),
                "swapFraction": round(r.swap_fraction, 3),
                "underMemoryPressure": bool(r.under_memory_pressure),
                "userWorkers": rec["user_workers"],
                "seedWorkers": rec["seed_workers"],
                "mbPerWorker": _res.MB_PER_WORKER,
                "reason": rec["reason"],
            }
        except Exception as exc:      # noqa: BLE001
            out["hostError"] = str(exc)[:160]
        # Oldest first for plotting. p50/p99/calls/retries were already being
        # written to every run_metrics row (see `latest` above) and simply
        # never projected into history -- widening this costs nothing extra,
        # no new write, no schema change, and is what lets the frontend plot
        # percentile spread and normalized retry/failure RATES over time
        # instead of only p95 and raw failure counts.
        out["history"] = [
            {"recordedAt": s.get("recordedAt"),
             "requestsPerSec": s.get("requests_per_sec", 0),
             "p50": s.get("p50", 0),
             "p95": s.get("p95", 0),
             "p99": s.get("p99", 0),
             "calls": s.get("calls", 0),
             "retries": s.get("retries", 0),
             "refused": s.get("refused", 0),
             "failures": s.get("failures", 0)}
            for s in reversed(samples)]
        out["limiterHistory"] = core._limiter_history(samples)
        return out

    return await core._off_loop(
        lambda: core._DETAIL_CACHE.get(("metrics", account_id, history, tuple(run_users), run_since), _read))


@app.get("/api/v2/migrations/{account_id}")
async def migration_detail(account_id: int, op: core.Operator = core.Depends(core.operator)):
    """One tenant pair in full: what moved, what failed, and why.

    Failures are grouped by REASON rather than listed per item. A migration
    that fails 50 contacts fails them for one cause, and a scrolling list of
    fifty identical HTTP 400s hides that -- the count and one example are
    what an operator acts on. The affected users are named for each cause,
    because "which mailboxes are affected" is the next question every time.
    """
    core.require_login(op)
    core._require_account_access(account_id, op)

    def _read() -> dict:
        src = accounts_auth.get_tenant_config(account_id, "source") or {}
        tgt = accounts_auth.get_tenant_config(account_id, "target") or {}
        # Filtered, not just listed. The slot is released by a daemon thread
        # in this process; restarting the server kills that thread while the
        # job it was watching carries on, so a finished delta sat in the
        # table with Repair disabled behind "runs when the migration
        # finishes". Deleting belongs on the write path -- a read says what
        # is true now and leaves the table alone.
        _jobs_here = [j for j in job_admission.list_active()
                      if j.get("account_id") == account_id
                      and job_admission.is_live(j)]
        out = {
            "accountId": account_id,
            "sourceDomain": src.get("domain") or "",
            "targetDomain": tgt.get("domain") or "",
            "progress": core._migration_progress(account_id),
            # Only for a live ORDERED run: which pass the counts below belong to.
            "run": core._run_pass(account_id),
            # Declared up here so the payload has ONE shape regardless of
            # whether this account has a ledger yet. The endpoint returns
            # early for an unconfigured account, and a client that has to
            # branch on which keys exist will eventually branch wrong.
            "items": [], "failures": [], "failedUsers": [], "users": [],
            "skipped": [], "uncopyable": [], "uncopyableCount": 0, "handWork": None,
            "relink": [], "repair": None, "moves": None,
            "running": bool(_jobs_here),
            # What a launch is refused over: a verify or tally only reads the ledger,
            # and admission lets a migration start beside one.
            "writing": any(j.get("job_name") not in core._READ_ONLY_JOBS for j in _jobs_here),
            # Which job, and since when. A bare boolean could not tell a
            # delta from a full migration, so pressing Run delta changed
            # nothing visible on the page: it moves the same counters a
            # finished migration already left sitting there, and a pass that
            # ended in one second never appeared at all.
            "activeJobs": [{"jobName": j.get("job_name") or "job",
                            "startedAt": j.get("started_at"),
                            "pid": j.get("pid")}
                           for j in _jobs_here],
            "error": "",
        }
        try:
            from config import Settings
            path = Settings(account_id=account_id).db_path
        except Exception as exc:      # noqa: BLE001
            out["error"] = str(exc)[:200]
            return out
        if not os.path.isfile(path):
            out["error"] = "this account has no migration ledger yet"
            return out

        try:
            with cpdb.ro(path) as conn:
                out["items"] = [
                    {"type": r["type"], "count": r["n"]}
                    for r in conn.execute(
                        "SELECT type, COUNT(*) n FROM id_mapping "
                        "GROUP BY type ORDER BY n DESC")]

                # Grouped by NORMALISED cause, in Python rather than SQL.
                #
                # Grouping on the raw message's first 120 characters was
                # useless: that window is mostly URL, and every Drive error
                # carries its own file id, so ONE cause became thousands of
                # groups of a few rows each -- a screen full of identical
                # "200 · acl" lines that hid the single reason behind them.
                # Stripping ids and URLs first is what turns 127,852 rows
                # into the two causes actually behind them.
                # Collapsed in SQL before it reaches Python. Identical raw
                # messages are extremely common -- 271,330 failed rows over
                # 12,198 distinct (type, message) pairs live -- and every
                # duplicate used to pay for its own pair of regex
                # substitutions in _group_failures.
                # Corpus-scoped, matching itemsFailed: a previous run's
                # deleted users must not appear as this run's failures.
                out["failures"] = core._group_failures(conn.execute(
                    "SELECT item_type, error_message, source_user, "
                    "       COUNT(*) AS n "
                    "FROM audit_log a WHERE a.status LIKE 'FAILED%' "
                    "AND EXISTS (SELECT 1 FROM identity_map m "
                    "            WHERE m.source_email = a.source_user) "
                    "GROUP BY item_type, error_message, source_user "
                    "LIMIT 200000"))

                # `notes` is where set_identity_status records why -- which
                # is now the enriched licence explanation rather than a raw
                # HTTP 400 (see main.explain_user_failure).
                # Every user with its state, so the report answers "which
                # mailboxes are finished" without a second page. Capped
                # because a 200-user tenant is a table, not a payload
                # problem, but a 20,000-user one would be.
                out["users"] = [
                    {"sourceUser": r["source_email"],
                     "targetUser": r["target_email"],
                     "status": r["status"] or "PENDING",
                     "services": r["services_done"] or ""}
                    for r in conn.execute(
                        "SELECT source_email, target_email, status, "
                        "services_done FROM identity_map "
                        "WHERE entity_type='user' "
                        "ORDER BY CASE status WHEN 'FAILED' THEN 0 "
                        "  WHEN 'RUNNING' THEN 1 WHEN 'PENDING' THEN 2 "
                        "  ELSE 3 END, source_email LIMIT 1000")]

                # statusAt is what lets the page say how old a failure is.
                # Without it, an error recorded 18 hours ago against target
                # accounts that have since been deleted and recreated reads
                # exactly like one from this minute -- 160 users appearing
                # broken while the run retrying them was working fine.
                # Skips, broken down by reason. Belongs on the DETAIL page
                # next to the counter that totals them -- it spent its first
                # deploy in the metrics endpoint, anchored onto a neighbour
                # that lived there, so the panel never rendered once.
                # Corpus-scoped from audit_log (not audit_counts, which has no
                # user dimension), matching itemsSkipped: excludes a previous
                # run's draft-email skips for users that no longer exist.
                out["skipped"] = [
                    {"status": r["status"], "count": r["n"]}
                    for r in conn.execute(
                        "SELECT status, COUNT(*) n FROM audit_log a "
                        "WHERE a.status LIKE 'SKIPPED%' "
                        "AND EXISTS (SELECT 1 FROM identity_map m "
                        "            WHERE m.source_email = a.source_user) "
                        "GROUP BY status ORDER BY n DESC")]
                out["uncopyableCount"], out["uncopyable"] = core._uncopyable(conn)
                out["handWork"] = core._hand_work(conn)
                out["relink"] = core._relinks(conn)
                out["moves"] = core._moves(conn)
                out["failedUsers"] = [
                    {"sourceUser": r["source_email"],
                     "targetUser": r["target_email"],
                     "status": r["status"],
                     "statusAt": r["status_at"] or "",
                     "detail": (r["notes"] or "")[:400]}
                    for r in conn.execute(
                        "SELECT source_email, target_email, notes, status, "
                        "       status_at "
                        "FROM identity_map "
                        "WHERE entity_type='user' "
                        "AND status IN ('FAILED','BLOCKED') "
                        "ORDER BY status, source_email")]
                # When did the current run start? Anything older than that
                # failed in a previous one and is queued to be retried.
                #
                # From active_jobs, which records it directly. The first
                # version inferred it as MIN(status_at) over RUNNING and
                # PENDING -- and PENDING includes users this run has not
                # touched, carrying timestamps from two days earlier, so the
                # inferred "start" landed BEFORE the failures it was meant to
                # age out and marked none of them. RUNNING alone would work
                # while a run is live and collapse the moment it finished.
                row = conn.execute(
                    "SELECT MIN(status_at) t FROM identity_map "
                    "WHERE status = 'RUNNING' AND status_at IS NOT NULL"
                ).fetchone()
                out["runStartedAt"] = core._run_started_at(
                    account_id, job_admission.list_active(),
                    row["t"] if row else None)

                # What THIS run has done, separately from the cumulative
                # totals. "817,673 items migrated" is the whole ledger, and a
                # delta adding seventy items to it moves that number by a
                # rounding error -- so a run that was working looked
                # identical to one that was not.
                out["sinceRun"] = core._progress_since(conn, out["runStartedAt"])
                # Who is actually working, so a run that is moving does not
                # look identical to one that has stalled.
                out["runningUsers"] = core._running_users(conn)

                # AFTER runStartedAt, which it consumes. Computed before it,
                # the scope was always empty and the folder warning counted
                # every stale row in the ledger -- the exact bug this scoping
                # exists to fix.
                #
                # The survey lives in this read so the page cannot show two
                # totals that disagree: served from its own endpoint the
                # header said 382 while the panel beside it said 383, because
                # the requests landed seconds apart on a run producing
                # failures continuously.
                try:
                    dd = core._ro_ledger(conn)
                    out["repair"] = core._repair_payload(
                        dd, account_id, since=out.get("runStartedAt") or None)
                except Exception as exc:      # noqa: BLE001
                    out["repair"] = {"error": str(exc)[:160]}
        except Exception as exc:      # noqa: BLE001 - report, never 500
            out["error"] = f"could not read the ledger: {str(exc)[:160]}"
        return out

    # Cached and deduplicated: see _SingleFlightCache. These are the most
    # expensive reads in the API by a wide margin, and this is the only
    # endpoint anything polls on a timer.
    #
    # asOf is stamped inside the cached value, so it ages with the data
    # rather than with the request. A page polling every 5s against a 15s
    # cache otherwise shows counters that freeze and then jump, with nothing
    # on screen explaining why -- on a run moving 40 items a second that is
    # a 600-item discrepancy against the ledger and looks like a bug.
    def _timed() -> dict:
        out = _read()
        out["asOf"] = _dt.datetime.now(_dt.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        return out

    return await core._off_loop(
        lambda: core._DETAIL_CACHE.get(("migration_detail", account_id), _timed))


@app.get("/api/v2/nodes/join")
async def node_join_details(reveal: bool = False,
                            op: core.Operator = core.Depends(core.operator)):
    """What a worker node needs to reach this coordinator.

    Superadmin-only, and that is not caution for its own sake: the node
    token is currently ONE shared secret for the whole control plane, and
    the claim body carries its own accountId -- so anything holding the
    token can claim users for any account, not just the one that read it
    here. Handing it to every signed-in client would turn a per-account
    credential boundary into none at all. Making the token per-account is
    the real fix and is not done yet; until it is, this stays behind the
    role that already spans accounts.

    The token is masked unless `reveal` is asked for explicitly, so the
    common case (checking whether nodes are configured at all) does not put
    a live credential on screen or in a screenshot.
    """
    core.require_login(op)
    core.require_superadmin(op)

    def _read() -> dict:
        token = os.getenv("BITPORT_NODE_TOKEN", "").strip()
        shown = token if reveal else (
            f"{token[:4]}{'•' * 12}{token[-4:]}" if len(token) > 8 else "")
        return {
            "enabled": bool(token),
            "token": shown,
            "revealed": bool(reveal and token),
            # What a node should POST to. The public origin works today and
            # is token-authenticated; a tailnet address is tighter and is
            # what BITPORT_COORDINATOR would be set to instead.
            "coordinatorUrl": os.getenv("BITPORT_PUBLIC_ORIGIN", "").strip(),
            "leaseSeconds": user_claims_mod.LEASE_SECONDS,
        }

    return await core._off_loop(_read)


@app.post("/api/v2/nodes/join-code")
async def create_join_code(req: core.JoinCodeRequest, op: core.Operator = core.Depends(core.operator)):
    """Mint a short, single-use code for adding a machine.

    Superadmin-only, for the same reason /nodes/join is: the node token this
    eventually hands over is ONE shared secret for the whole control plane,
    and the claim body carries its own accountId -- so anything holding it
    can claim users for any account. Making the token per-account is the
    real fix and is not done yet.

    What the code changes is exposure over TIME, not who may ask. Copying
    the 43-character token onto a laptop by hand leaves it in a clipboard, a
    chat message and usually a screenshot, and it never expires. A code is
    dead in fifteen minutes and after one use.
    """
    core.require_login(op)
    core.require_superadmin(op)
    account_id = req.account_id if req.account_id is not None else op.account_id
    core._require_account_access(account_id, op)
    if account_id is None:
        raise core.HTTPException(400, "no account to make a join code for")

    def _make() -> dict:
        code, expires_at = join_codes.create(
            account_id, created_by=str(op.name or "")[:200])
        return {"code": code, "expiresAt": expires_at,
                "lifetimeSeconds": join_codes.LIFETIME_S,
                "accountId": account_id}
    return await core._off_loop(_make)


@app.get("/api/v2/j/{code}")
async def redeem_join_code(code: str, request: core.Request, sh: bool = False):
    """Spend a join code and return an installer that has everything in it.

    UNAUTHENTICATED, necessarily: the machine running this has no credential
    yet -- collecting one is the entire point. What stands in for auth is
    that the code is single-use, expires in fifteen minutes, is stored only
    as a hash, and is rate limited per source address.

    Served as a script rather than JSON so the whole join is one line the
    operator can read off a screen and type. The script itself is trivial --
    it sets three environment variables and pipes the real installer, which
    stays the single canonical copy on GitHub.

    The coordinator URL is taken from the request, not from configuration:
    it is by definition an address the joining machine could reach, because
    it just reached it. BITPORT_PUBLIC_ORIGIN is empty on any install
    without a public domain, which is every LAN and tailnet one.
    """
    addr = (request.client.host if request.client else "") or ""
    token = os.getenv("BITPORT_NODE_TOKEN", "").strip()
    if not token:
        raise core.HTTPException(503, "this control plane is not accepting nodes "
                                 "(BITPORT_NODE_TOKEN is not set)")

    def _spend() -> int:
        try:
            return join_codes.redeem(code, addr=addr)
        except join_codes.JoinCodeError as exc:
            raise core.HTTPException(400, str(exc)) from exc

    account_id = await core._off_loop(_spend)

    # The origin the browser/CLI actually used, honouring the proxy that
    # terminated TLS -- Caddy sits in front of this on every real install.
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    origin = f"{proto}://{host}" if host else str(request.base_url).rstrip("/")
    raw = ("https://raw.githubusercontent.com/exswooning/psychic-telegram/"
           "workspace-migrator")

    if sh:
        body = (f"#!/usr/bin/env bash\n"
                f"BITPORT_COORDINATOR='{origin}' \\\n"
                f"BITPORT_NODE_TOKEN='{token}' \\\n"
                f"BITPORT_ACCOUNT='{account_id}' \\\n"
                f'  bash -c "$(curl -fsSL {raw}/install_node.sh)"\n')
    else:
        body = (f"$env:BITPORT_COORDINATOR='{origin}'\n"
                f"$env:BITPORT_NODE_TOKEN='{token}'\n"
                f"$env:BITPORT_ACCOUNT='{account_id}'\n"
                f"irm {raw}/install_node.ps1 | iex\n")
    # no-store: this body contains a live credential, and a proxy or browser
    # keeping it would outlive the single use that bounds it.
    return core.Response(content=body, media_type="text/plain",
                    headers={"Cache-Control": "no-store"})


@app.get("/api/v2/claims")
async def claims_list(op: core.Operator = core.Depends(core.operator)):
    """Who is migrating what, for this account. Operator-facing, so it goes
    through the session dependency rather than the node token."""
    core.require_login(op)

    def _read() -> dict:
        return {"claims": user_claims_mod.claims(op.account_id),
                "summary": user_claims_mod.summary(op.account_id)}
    return await core._off_loop(_read)


@app.get("/api/v2/setup/tenant-inventory/scan")
async def get_tenant_inventory_scan(side: str,
                                    op: core.Operator = core.Depends(core.operator)):
    """The last deep scan's result, or its in-flight state."""
    if side not in ("source", "target"):
        raise core.HTTPException(400, "side must be source or target")
    core.require_login(op)

    def _read() -> dict:
        path = core._inventory_scan_path(side, op.account_id)
        if not os.path.isfile(path):
            return {"running": False, "present": False}
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception as exc:      # noqa: BLE001
            return {"running": False, "present": False,
                    "error": f"could not read scan result: {str(exc)[:120]}"}

        # A scan is keyed by (account, side), not by domain, so a tenant
        # swap on this side leaves the previous tenant's walk on disk under
        # the same key. The panel adopts any scan reported present, so
        # serving a superseded one shows the old tenant as the new one.
        ok, current = core._scan_domain_matches(data, side, op.account_id)
        if not ok:
            return {"running": False, "present": False,
                    "supersededDomain": data.get("domain"),
                    "currentDomain": current}

        data["present"] = True
        # How old the answer is, so the page can say so rather than
        # presenting a stale walk of the tenant as what is there now.
        finished = data.get("finishedAt")
        data["ageSeconds"] = (round(time.time() - finished, 1)
                              if finished else None)
        return core._mark_stale_scan(data)

    return await core._off_loop(_read)


@app.get("/api/v2/setup/scope-options")
async def get_scope_options(side: str, op: core.Operator = core.Depends(core.operator)):
    """What a scope chooser should offer, and which entries it may not drop.

    `required` is returned separately so the UI can render those as fixed
    rather than as unchecked boxes someone can turn off. Deselecting one
    does not produce a narrower migration -- a delegated token request fails
    WHOLE if any requested scope is ungranted, so it produces a tenant that
    cannot migrate at all. The server unions them back regardless; the UI
    showing them as locked is what stops the operator being surprised by
    that.
    """
    if side not in ("source", "target"):
        raise core.HTTPException(400, "side must be source or target")
    core.require_login(op)

    def _read() -> dict:
        import verify_scopes
        from config import Settings

        s = Settings(account_id=op.account_id)
        required = sorted(verify_scopes.required_scopes(s, side))
        everything = sorted(verify_scopes.grant_scopes(s, side))
        return {
            "side": side,
            "required": required,
            "optional": sorted(set(everything) - set(required)),
            "default": everything,
        }

    return await core._off_loop(_read)


@app.get("/api/v2/setup/tenant-inventory")
async def get_tenant_inventory(side: str, limit: int = 250, deep: bool = False,
                               account_id: int | None = None,
                               op: core.Operator = core.Depends(core.operator)):
    """How many accounts this tenant has, and the data each one holds.

    Explicit-trigger only, never on a poll path: this makes two live Google
    calls per account, and webui_spa.py's "no live API call on a poll loop"
    rule exists for exactly this shape of endpoint. The setup panel fetches
    it once, after setup succeeds.

    `limit` bounds the per-account probing, not the account count -- the
    headcount is always the true one, and `truncated` says when the rows
    below it are a subset.

    account_id lets a superadmin read ANOTHER account's tenant -- the "all
    configured domains" list spans accounts, so opening one of those cards
    has to reach the tenant it belongs to, not the caller's. Omitted, it is
    the caller's own; given, _require_account_access refuses it unless the
    caller is that account or a superadmin, the same gate every other
    cross-account read here uses.
    """
    if side not in ("source", "target"):
        raise core.HTTPException(400, "side must be source or target")
    core.require_login(op)
    who = op.account_id if account_id is None else account_id
    if account_id is not None:
        core._require_account_access(account_id, op)

    def _read() -> dict:
        import tenant_inventory
        from config import Settings

        # Settings(account_id=...), never bare: bare reads the legacy
        # env.sh tenant and would report a different customer's headcount
        # back to this caller. Enforced by tests/test_account_scoping.py.
        return tenant_inventory.snapshot(
            Settings(account_id=who), side, limit=limit, deep=deep)

    return await core._off_loop(_read)


@app.get("/api/v2/setup/readiness")
async def setup_readiness(side: str, purpose: str = "migrate", account_id: int | None = None,
                          op: core.Operator = core.Depends(core.operator)):
    """Is this side ready for a migration or a seed -- asked of Google as that domain's own
    admin, per scope and per service (readiness.py), not inferred from setup's result."""
    if side not in ("source", "target") or purpose not in ("migrate", "seed"):
        raise core.HTTPException(400, "side must be source|target and purpose migrate|seed")
    core.require_reader(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)

    def _read() -> dict:
        import readiness
        from config import Settings
        return readiness.check(Settings(account_id=aid), side, purpose)
    return await core._off_loop(_read)


@app.get("/api/v2/setup/capacity")
async def setup_capacity(side: str, account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """Users and Drive storage of one side, asked of Google as its admin. A field that
    could not be read is null with the reason under `errors`."""
    if side not in ("source", "target"):
        raise core.HTTPException(400, "side must be source or target")
    core.require_reader(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)

    def _read() -> dict:
        import tenant_capacity
        from config import Settings
        return tenant_capacity.read(Settings(account_id=aid), side)
    return await core._off_loop(_read)


@app.post("/api/v2/setup/reuse-key")
async def reuse_key(body: core.ReuseKey, op: core.Operator = core.Depends(core.operator)):
    """Superadmin: give an account's side the key another account already holds on this
    box. Delegation follows the key's client id, so nothing needs granting again."""
    to = body.account_id if body.account_id is not None else op.account_id

    def _copy() -> tuple[bool, str]:
        fside = body.from_side or body.side
        src_cfg = accounts_auth.get_tenant_config(body.from_account_id, fside) or {}
        src = src_cfg.get("sa_key_path") or ""
        src = src if os.path.isabs(src) else os.path.join(core.HERE, src)
        if not src_cfg.get("domain") or not os.path.isfile(src):
            return False, f"account {body.from_account_id} has no {fside} key on this server"
        dest_dir = os.path.join(core.HERE, "keys", str(to))
        dest = os.path.join(dest_dir, f"{body.side}-sa.json")
        have = (accounts_auth.get_tenant_config(to, body.side) or {}).get("sa_key_path") or ""
        have = have if os.path.isabs(have) else os.path.join(core.HERE, have)
        held = have if have and os.path.isfile(have) else (dest if os.path.exists(dest) else "")
        if held:
            import provision_gcp
            # The SAME key already here (its domain or admin never recorded -- live, account 7's
            # source had dharan's key and no admin, so readiness said "no source domain or admin
            # set up"): complete the record. Any other key is never overwritten.
            if provision_gcp.client_id_of(held) != provision_gcp.client_id_of(src):
                return False, f"account {to} already has a different {body.side} key; it is never overwritten"
            accounts_auth.update_tenant_config(to, body.side, domain=src_cfg["domain"],
                                               admin_email=src_cfg.get("admin_email") or None)
            return True, f"{body.side} record of {src_cfg['domain']} completed from account {body.from_account_id}"
        os.makedirs(dest_dir, exist_ok=True)
        shutil.copyfile(src, dest)
        os.chmod(dest, 0o600)
        accounts_auth.update_tenant_config(to, body.side, domain=src_cfg["domain"], sa_key_path=dest,
                                           admin_email=src_cfg.get("admin_email") or None)
        return True, f"{body.side} key of {src_cfg['domain']} copied from account {body.from_account_id}"
    return await core._gated(op, "setup.reuse_key", body, f"account:{to}", _copy,
                        extra_check=core.require_superadmin)


@app.get("/api/v2/setup/tenant-config")
async def get_tenant_config_status(side: str, account_id: int | None = None,
                                   op: core.Operator = core.Depends(core.operator)):
    """One side's setup as Bitport holds it: domain, admin, whether a key is on file, its client ID and scopes."""
    if side not in ("source", "target"):
        raise core.HTTPException(400, "side must be source or target")
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)

    def _read() -> dict:
        cfg = accounts_auth.get_tenant_config(aid, side) or {}
        has_key = bool(cfg.get("sa_key_path")) and os.path.isfile(cfg["sa_key_path"])
        client_id = ""
        scopes: list[str] = []
        if has_key:
            import provision_gcp
            import verify_scopes
            from config import Settings

            client_id = provision_gcp.client_id_of(cfg["sa_key_path"])
            try:
                scopes = verify_scopes.required_scopes(
                    Settings(account_id=aid), side)
            except Exception:      # noqa: BLE001 - advisory only
                scopes = []
        return {"side": side, "domain": cfg.get("domain") or "",
                "adminEmail": cfg.get("admin_email") or "",
                "hasKey": has_key, "clientId": client_id, "scopes": scopes}
    return await core._off_loop(_read)


@app.get("/api/v2/setup/verified-domains")
async def verified_domains(account_id: int | None = None,
                           op: core.Operator = core.Depends(core.operator)):
    """Every domain this caller has set up (source and/or target), with its
    real functional DWD status -- the same token-per-scope check dwd_status
    runs, just scoped to whoever is asking instead of always reading the
    legacy env.sh globals, and covering both sides in one call instead of
    one request per side.

    This is what answers "which domains have I actually finished setting
    up and can use" once Quick Setup has run -- reading it back needs no
    browser and no re-running any part of the wizard, since delegation
    itself was already granted; this only asks Google whether tokens for
    it are live yet.

    A side with no domain on file yet is left out of the list entirely --
    "never set up" is not the same claim as "set up but not verified",
    and showing it here as some kind of failure would be exactly that
    conflation.

    account_id names whose domains to report. Without it this always
    answered about the caller, so an operator picking a different tenant in
    the chooser got their OWN domains back and no indication of it -- the
    two things a chooser exists to distinguish, rendered identically.
    """
    core.require_login(op)
    account_id = account_id if account_id is not None else op.account_id
    core._require_account_access(account_id, op)

    def _check_side(side: str) -> dict | None:
        import verify_scopes
        from config import Settings

        if account_id is not None:
            cfg = accounts_auth.get_tenant_config(account_id, side) or {}
            domain = cfg.get("domain") or ""
            admin_email = cfg.get("admin_email") or ""
            if not domain:
                return None
            s = Settings(account_id=account_id)
        else:
            # The legacy/tunnel caller has no tenant_configs row at all --
            # env.sh is still its real source of truth (see full_setup.py's
            # own account_id is None handling).
            s = Settings()
            domain = s.source_domain if side == "source" else s.target_domain
            admin_email = s.source_admin if side == "source" else s.target_admin
            if not domain:
                return None

        key, subject = verify_scopes._key_and_subject(s, side)
        if not os.path.isfile(key) or not subject:
            return {"side": side, "domain": domain, "adminEmail": admin_email,
                    "status": "not_set_up", "live": 0, "total": 0}
        try:
            scopes = verify_scopes.required_scopes(s, side)
            rows = verify_scopes.verify(s, side, scopes)
            if verify_scopes.unanswered(rows):
                raise RuntimeError(verify_scopes.unanswered(rows))
            missing = [r["scope"] for r in rows if not r["ok"]]
            live = len(rows) - len(missing)
            status = ("verified" if not missing
                      else "pending" if live > 0 else "not_verified")
            return {"side": side, "domain": domain, "adminEmail": admin_email,
                    "status": status, "live": live, "total": len(rows)}
        except Exception as exc:      # noqa: BLE001 - report, do not 500
            return {"side": side, "domain": domain, "adminEmail": admin_email,
                    "status": "error", "live": 0, "total": 0,
                    "error": str(exc)[:200]}

    def _read() -> dict:
        domains = [d for d in (_check_side("source"), _check_side("target"))
                  if d is not None]
        return {"domains": domains}
    return await core._off_loop(_read)


@app.get("/api/v2/setup/all-domains")
async def all_configured_domains(op: core.Operator = core.Depends(core.operator)):
    """Every domain configured on this box, across accounts.

    verified_domains answers "the CURRENT source and target for one account",
    which is two cards. But a setup overwrites the role it targets -- set a
    new source up and the old one is gone from that view -- and a tenant can
    be configured under a different account entirely (an operator account,
    the automation account). So "which domains have I actually set up
    anywhere" had no answer on any page, and a domain that was really there
    looked missing.

    Superadmin sees every account's rows; anyone else sees only their own --
    the same account isolation every other read here enforces. No live
    Google call: this lists what is CONFIGURED (domain, admin, whether the
    key file is on disk and its client id), fast, so it can render the whole
    map at once. Live delegation status stays the per-card check the caller
    triggers by opening one.
    """
    core.require_login(op)
    is_super = bool(getattr(op, "is_superadmin", False))

    def _read() -> dict:
        import provision_gcp
        rows: list[dict] = []
        with cpdb.ro() as conn:
            q = ("SELECT t.account_id, t.side, t.domain, t.admin_email, "
                 "t.sa_key_path, a.email AS account_email "
                 "FROM tenant_configs t "
                 "LEFT JOIN accounts a ON a.id = t.account_id "
                 "WHERE t.domain IS NOT NULL AND t.domain != ''")
            params: tuple = ()
            if not is_super:
                q += " AND t.account_id = ?"
                params = (op.account_id,)
            q += " ORDER BY t.account_id, t.side"
            db_rows = conn.execute(q, params).fetchall()
        def _abs(k: str) -> str:
            return os.path.join(core.HERE, k) if k and not os.path.isabs(k) else k
        for r in db_rows:
            abspath = _abs(r["sa_key_path"] or "")
            has_key = bool(abspath) and os.path.isfile(abspath)
            client_id = provision_gcp.client_id_of(abspath) if has_key else ""
            rows.append({
                "accountId": r["account_id"],
                "accountEmail": r["account_email"] or "",
                "side": r["side"],
                "domain": r["domain"],
                "adminEmail": r["admin_email"] or "",
                "hasKey": has_key,
                "clientId": client_id,
                "superseded": False,
            })

        # Overwritten domains -- ones a setup replaced in a slot. Kept so a
        # domain a person set up never vanishes; marked so the UI can show it
        # as history rather than an active pair. Same account scoping.
        emails = {r["account_id"]: r["account_email"] for r in db_rows}
        # A domain that is back in the slot it was evicted from is not
        # history any more. Re-linking one leaves its old eviction row
        # standing, and the page then showed the SAME domain twice under one
        # account -- once live, once struck through -- which is exactly the
        # "it bumped my domain" reading the row exists to prevent. The live
        # card already represents it; the row stays in the table because the
        # eviction did happen, it just no longer holds.
        live = {(r["account_id"], r["side"], (r["domain"] or "").lower())
                for r in db_rows}
        for sup in accounts_auth.list_superseded(
                None if is_super else op.account_id):
            if (sup["account_id"], sup["side"],
                    (sup["domain"] or "").lower()) in live:
                continue
            abspath = _abs(sup.get("key_path") or "")
            has_key = bool(abspath) and os.path.isfile(abspath)
            rows.append({
                "accountId": sup["account_id"],
                "accountEmail": emails.get(sup["account_id"], ""),
                "side": sup["side"],
                "domain": sup["domain"],
                "adminEmail": sup.get("admin_email") or "",
                "hasKey": has_key,
                "clientId": (provision_gcp.client_id_of(abspath)
                             if has_key else ""),
                "superseded": True,
                # Addressable, not just displayable. (account_id, side) names
                # the LIVE occupant of a slot, so it cannot identify a row
                # this one was evicted from -- without the id, picking a
                # superseded domain would silently link whatever replaced it.
                "supersededId": sup["id"],
                "replacedBy": sup.get("replaced_by") or "",
                "supersededAt": sup.get("superseded_at") or "",
            })
        return {"domains": rows, "superadmin": is_super}
    return await core._off_loop(_read)


@app.get("/api/v2/domain-guard/status")
async def domain_guard_status(domain: str, op: core.Operator = core.Depends(core.operator)):
    """Is this domain protected, and if not, who turned that off and why.

    Read-only and available to any signed-in caller (require_login, not
    require_superadmin) -- it names no secret, and the seed/reset forms
    need it to decide whether to offer "declare a sandbox" at all. Only
    the write side (revoke/restore) is superadmin-gated.
    """
    core.require_login(op)

    def _read() -> dict:
        import domain_guard
        d = domain.strip().lower()
        protected = domain_guard.is_protected(d)
        source_reason = domain_guard.source_refuse_reason(d)
        rec = None if source_reason else domain_guard.revocations().get(d)
        return {
            "domain": d, "protected": protected,
            # immutable: nothing can lift it -- a government domain, or PROTECTED_DOMAINS.
            # An undeclared source is refused (sourceRefused) but CAN be declared a
            # sandbox (the operator's rule, 2026-10-23); marking it immutable disabled
            # the very toggle that declares one.
            "immutable": domain_guard.is_government(d) or d in domain_guard.env_domains(),
            "sourceRefused": bool(source_reason),
            "reason": source_reason or domain_guard.refuse_reason(d),
            "revokedBy": (rec or {}).get("by"),
            "revokedReason": (rec or {}).get("reason"),
            "revokedAt": (rec or {}).get("at"),
        }
    return await core._off_loop(_read)


@app.post("/api/v2/domain-guard/revoke")
async def domain_guard_revoke(body: core.DomainGuardRevoke,
                              op: core.Operator = core.Depends(core.operator)):
    """Declare a domain a sandbox: the seeder and reset/wipe tooling may
    empty or overwrite it from here on.

    This is the ONE control that turns a client tenant into something the
    seeding and reset tooling is allowed to destroy, so it gets everything
    the destructive actions it unblocks already get -- a typed-domain
    match, a required reason, and the same audit trail (_gated) -- plus
    domain_guard's own on-the-record revocation, which the startup banner
    reads back every boot so a forgotten revocation cannot stay silent.
    """
    domain = body.domain.strip().lower()
    if body.confirm_domain.strip().lower() != domain:
        raise core.HTTPException(
            400, f"typed {body.confirm_domain!r} does not match {domain!r}")

    def _revoke() -> tuple[bool, str]:
        import domain_guard
        try:
            rec = domain_guard.revoke(domain, op.name, body.reason)
        except (ValueError, domain_guard.DomainGuardUnavailable) as exc:
            return False, str(exc)
        return True, f"protection off since {rec['at']}"
    return await core._gated(op, "domain_guard.revoke", body, domain, _revoke,
                        extra_check=core.require_superadmin)


@app.post("/api/v2/domain-guard/restore")
async def domain_guard_restore(body: core.DomainGuardRestore,
                               op: core.Operator = core.Depends(core.operator)):
    """Put a domain back under protection. No typed-confirm gate -- this is
    the SAFE direction, the one that stops something being destroyed rather
    than the one that allows it."""
    domain = body.domain.strip().lower()

    def _restore() -> tuple[bool, str]:
        import domain_guard
        was_off = domain_guard.restore(domain)
        return True, ("protection restored" if was_off
                      else "was already protected")
    return await core._gated(op, "domain_guard.restore", body, domain, _restore,
                        extra_check=core.require_superadmin)


@app.post("/api/v2/setup/link-domains")
async def link_domains(body: core.LinkDomains, op: core.Operator = core.Depends(core.operator)):
    """Form a migration pair from two ALREADY-configured domains, reusing
    their existing keys -- no re-running setup.

    Delegation is granted on a tenant for a service account's CLIENT ID, not
    for whichever Bitport account happens to hold the key file. So copying an
    existing key into this account's source/target slot carries its live
    delegation with it -- which is what lets "connect two set-up domains"
    work without re-granting anything in any Admin Console.

    Superadmin to pull a key from another account (the domains are set up
    under different accounts); _require_account_access enforces it. The pair
    lands on the CALLER's account -- that is the account the migration then
    runs under -- and any key already in the caller's own slot is backed up
    first, so the link is reversible and never loses a key.
    """
    core.require_login(op)
    for side in (body.source_side, body.target_side):
        if side not in ("source", "target"):
            raise core.HTTPException(400, "side must be source or target")
    core._require_account_access(body.source_account_id, op)
    core._require_account_access(body.target_account_id, op)
    target = (f"{body.source_account_id}:{body.source_side} -> "
              f"{body.target_account_id}:{body.target_side}")

    def _cfg(account_id: int, side: str, sup_id: int | None) -> dict:
        """The live occupant of a slot, or the superseded row named by id.

        Normalised to get_tenant_config's shape so the copy below does not
        care which it got -- the superseded table spells the key `key_path`
        and the live one `sa_key_path`, and mixing those up would copy an
        empty path and report success.
        """
        if sup_id is None:
            return accounts_auth.get_tenant_config(account_id, side) or {}
        # Scoped to the account already checked above, so an id belonging to
        # someone else's account cannot be reached by guessing a number.
        for row in accounts_auth.list_superseded(account_id):
            if row["id"] == sup_id and row["side"] == side:
                return {"domain": row["domain"],
                        "admin_email": row.get("admin_email") or "",
                        "sa_key_path": row.get("key_path") or ""}
        return {}

    def _link() -> tuple[bool, str]:
        import shutil
        scfg = _cfg(body.source_account_id, body.source_side,
                    body.source_superseded_id)
        tcfg = _cfg(body.target_account_id, body.target_side,
                    body.target_superseded_id)
        if not scfg.get("domain"):
            return False, "the chosen source is not configured"
        if not tcfg.get("domain"):
            return False, "the chosen target is not configured"

        def _abs(k: str) -> str:
            return os.path.join(core.HERE, k) if k and not os.path.isabs(k) else k
        s_src = _abs(scfg.get("sa_key_path") or "")
        s_tgt = _abs(tcfg.get("sa_key_path") or "")
        if not (s_src and os.path.isfile(s_src)):
            return False, f"source {scfg['domain']} has no key on file"
        if not (s_tgt and os.path.isfile(s_tgt)):
            return False, f"target {tcfg['domain']} has no key on file"

        # Refuse a pair that would run both sides on ONE service account.
        #
        # Delegation is per client id, so a single service account CAN be
        # granted on both tenants and the pair would appear to work. What
        # it destroys is the separation the design rests on: the source
        # credential is then literally the target credential, and the
        # read-only source guarantee can never be restored, because
        # narrowing one side narrows the other.
        #
        # Confirmed live on account 68: linking a domain recorded on the
        # source side into the target slot copied source-sa.json over
        # target-sa.json, and both slots ended up on client
        # 118368418221303140838. It read as a healthy green pair, and only
        # a key-by-key comparison showed it.
        import provision_gcp
        s_cid = provision_gcp.client_id_of(s_src)
        t_cid = provision_gcp.client_id_of(s_tgt)
        if s_cid and t_cid and s_cid == t_cid:
            return False, (
                f"{scfg['domain']} and {tcfg['domain']} would both run on "
                f"service account {s_cid}, so the source credential would BE "
                "the target credential -- the source could write to the "
                "tenant it is supposed to only read. Set one of the two up "
                "in the Setup Wizard so it gets a service account of its "
                "own, then link them.")

        # Record what these slots hold NOW, while their keys are still the outgoing
        # ones. accounts_auth.update_tenant_config snapshots too, but it runs AFTER the
        # copy below, when the slot's file already holds the INCOMING key -- so the
        # "backup" of the evicted domain was a copy of the domain that replaced it,
        # and re-linking the evicted domain later wired it to the wrong tenant's key
        # (delegation 0/11, reported as a healthy link). snapshot_superseded is
        # idempotent, so the later call becomes a no-op.
        for slot, cfg in (("source", scfg), ("target", tcfg)):
            accounts_auth.snapshot_superseded(op.account_id, slot, cfg["domain"])

        dest_dir = os.path.join(core.HERE, "keys", str(op.account_id))
        os.makedirs(dest_dir, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        for role, src_file in (("source", s_src), ("target", s_tgt)):
            dest = os.path.join(dest_dir, f"{role}-sa.json")
            # Linking a domain that ALREADY occupies this slot on this
            # account points the copy at its own destination, and
            # shutil.copy2 raises SameFileError -- which failed the whole
            # link, so a pair could be set once and never re-confirmed or
            # half-changed afterwards. Confirmed live: re-running the same
            # pick returned "'keys/68/target-sa.json' and
            # 'keys/68/target-sa.json' are the same file". Nothing to copy
            # and nothing to back up; the slot is already what was asked
            # for.
            if os.path.isfile(dest) and os.path.samefile(src_file, dest):
                continue
            # Back up anything already in this slot -- never lose a key the
            # caller's account already had, so the link is reversible.
            if os.path.isfile(dest):
                shutil.copy2(dest, f"{dest}.bak-{stamp}")
            shutil.copy2(src_file, dest)
        accounts_auth.update_tenant_config(
            op.account_id, "source", domain=scfg["domain"],
            admin_email=scfg.get("admin_email") or "",
            sa_key_path=f"keys/{op.account_id}/source-sa.json")
        accounts_auth.update_tenant_config(
            op.account_id, "target", domain=tcfg["domain"],
            admin_email=tcfg.get("admin_email") or "",
            sa_key_path=f"keys/{op.account_id}/target-sa.json")
        detail = f"{scfg['domain']} -> {tcfg['domain']}"
        d_ok, d_detail = core._start_discovery(op.account_id, scfg["domain"], tcfg["domain"])
        detail += f"; discovery {'started' if d_ok else 'not started'}: {d_detail}"
        return True, detail + core._license_headroom_warning(op.account_id)

    return await core._gated(op, "setup.link_domains", body, target, _link)


@app.post("/api/v2/nodes/connect")
async def connect_to_coordinator(req: core.ConnectRequest,
                                 op: core.Operator = core.Depends(core.operator)):
    """Join THIS machine to another Bitport as a worker node.

    The other half of the join code. The code already turns joining into one
    line, but that line still needs a terminal -- and a machine running this
    UI does not need one: it can redeem the code itself and write its own
    node.env.

    Runs on the machine being joined, by its own admin, against a
    coordinator they hold a code for. It is an outbound call, the same one
    the installer makes; nothing here lets a coordinator reach in.
    """
    core.require_login(op)
    core.require_superadmin(op)

    coordinator, code = req.coordinator.strip(), req.code.strip()
    if req.command and not (coordinator and code):
        # Paste the whole line rather than picking it apart by hand -- it is
        # on the clipboard already, and splitting a URL correctly is exactly
        # the sort of step that gets done wrong once and blamed on the tool.
        m = re.search(r"(https?://[^\s'\"]+)/api/v2/j/([A-Za-z0-9-]+)",
                      req.command)
        if m:
            coordinator, code = m.group(1), m.group(2)
    if not coordinator or not code:
        raise core.HTTPException(400, "need a coordinator address and a join code "
                                 "-- or paste the whole command line")
    if not coordinator.startswith(("http://", "https://")):
        coordinator = "https://" + coordinator

    def _join() -> dict:
        import urllib.request
        url = f"{coordinator.rstrip('/')}/api/v2/j/{code}?sh=true"
        try:
            with urllib.request.urlopen(url, timeout=30) as resp:
                body = resp.read().decode()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode()[:200]
            raise core.HTTPException(400, f"the coordinator refused that code: "
                                     f"{detail}") from exc
        except Exception as exc:      # noqa: BLE001
            raise core.HTTPException(400, f"cannot reach {coordinator}: "
                                     f"{str(exc)[:160]}") from exc

        # The redeem route serves a shell script that sets exactly these.
        got = dict(re.findall(r"(BITPORT_[A-Z_]+)='([^']*)'", body))
        token = got.get("BITPORT_NODE_TOKEN", "")
        account = got.get("BITPORT_ACCOUNT", "")
        if not token:
            raise core.HTTPException(502, "the coordinator's reply carried no node "
                                     "token -- is it running a current Bitport?")

        # Written where node_agent.py and both installers look for it, mode
        # 600: a token in a world-readable file is a token every process on
        # this machine has.
        path = os.path.join(core.HERE, "node.env")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"BITPORT_COORDINATOR={got.get('BITPORT_COORDINATOR', coordinator)}\n")
            fh.write(f"BITPORT_NODE_TOKEN={token}\n")
            fh.write(f"BITPORT_NODE_ID={socket.gethostname()}\n")
            fh.write(f"BITPORT_ACCOUNT={account}\n")
        # Start it now, rather than printing a command for someone to run.
        #
        # A node that has joined but has no agent running is invisible and
        # inert: it shows offline on the coordinator's Machines list, and
        # pressing Start does nothing to it, with nothing anywhere saying
        # why. Observed exactly once, which was enough -- a laptop sat
        # "offline, 7h ago" because joining and running were two steps and
        # only the first had happened.
        agent = core._start_node_agent()
        return {"ok": True, "coordinator": got.get("BITPORT_COORDINATOR", coordinator),
                "accountId": int(account) if account.isdigit() else None,
                "nodeId": socket.gethostname(), "envPath": path,
                "agentStarted": agent["started"], "agentDetail": agent["detail"]}
    return await core._off_loop(_join)


@app.get("/api/v2/nodes/join-code/status")
async def join_code_status(code: str, op: core.Operator = core.Depends(core.operator)):
    """Has a machine redeemed this code yet?

    The page that minted it polls this, because until now the operator ran a
    command on another computer and came back to a page still saying zero
    nodes, with nothing to say whether it had worked.

    Superadmin-gated even though the caller must already know the code:
    otherwise this answers "does this code exist" for anyone who asks, which
    is a probe oracle against the one thing standing in for authentication
    on the redeem route.
    """
    core.require_login(op)
    core.require_superadmin(op)

    def _read() -> dict:
        return join_codes.status(code)
    return await core._off_loop(_read)


@app.get("/api/v2/nodes/directive")
async def get_node_directive(account_id: int, node_id: str = "",
                             _: None = core.Depends(core.node_auth)):
    """What a node should be doing. Polled BY the node, never pushed to it.

    node_auth, not a session: the caller is a machine holding the node
    token. It is deliberately the only thing the coordinator tells a node,
    and it tells it only when asked -- nothing here opens a connection to a
    node, which is the property that keeps a compromised dashboard from
    becoming a way onto every machine holding service-account keys.
    """
    def _read() -> dict:
        # Both reads inside the one connection: the second used to sit after
        # the `with` had closed it, which every caller saw as a 500.
        with cpdb.ro() as conn:
            row = conn.execute(
                "SELECT run, services, kind, seed_body, updated_at "
                "FROM node_directives WHERE account_id=?",
                (account_id,)).fetchone()
            # AND the tenant's directive with this machine's own switch, so
            # a laptop can be excluded from a run without stopping the run.
            # An unknown node_id is treated as allowed: a node that has not
            # heartbeated yet must not be silently idle on its first poll,
            # which would look exactly like a broken install.
            takes = True
            if node_id:
                n = conn.execute("SELECT takes_work FROM fleet_nodes "
                                 "WHERE node_id=?", (node_id,)).fetchone()
                takes = bool(n["takes_work"]) if n else True
        run = bool(row["run"]) if row else False
        seed_body = None
        if row and row["seed_body"]:
            try:
                seed_body = json.loads(row["seed_body"])
            except (TypeError, ValueError):
                # A row a future column shape cannot parse must not take the
                # whole poll down -- the node just sees no seed body and
                # logs a refusal, the same as any other bad request.
                seed_body = None
        return {"accountId": account_id,
                "run": run and takes,
                "tenantRun": run,
                "takesWork": takes,
                "kind": (row["kind"] if row else "migrate") or "migrate",
                "seed": seed_body,
                "services": (row["services"] if row else "") or "",
                "updatedAt": row["updated_at"] if row else ""}
    return await core._off_loop(_read)


@app.post("/api/v2/nodes/directive")
async def set_node_directive(req: core.DirectiveRequest,
                             op: core.Operator = core.Depends(core.operator)):
    """Turn a tenant's node work on or off.

    Writes an intention; it does not reach out to anything. A node applies
    it the next time it asks, which is within its poll interval.
    """
    core.require_login(op)
    core.require_superadmin(op)
    account_id = req.account_id if req.account_id is not None else op.account_id
    core._require_account_access(account_id, op)
    if account_id is None:
        raise core.HTTPException(400, "no account to set a directive for")
    kind = (req.kind or "migrate").strip().lower()
    if kind not in ("migrate", "seed"):
        raise core.HTTPException(400, f"kind must be 'migrate' or 'seed', got {kind!r}")
    seed_body_json = ""
    if kind == "seed" and req.run:
        # Validated with the SAME function a local seed uses -- domain_guard,
        # the typed-domain confirmation, scale, users, the worker ceiling --
        # before a single byte is written. A directive that fails this can
        # never reach a node to fail there instead, silently, in a log an
        # operator has no route to.
        import webui
        argv, _env, err = webui.seed_argv(req.seed or {}, account_id)
        if err:
            raise core.HTTPException(400, err)
        seed_body_json = json.dumps(req.seed or {})

    def _write() -> dict:
        # Audited: this starts writes against a live tenant from a machine
        # that is not this one, and "who turned this on" is the first
        # question after a surprise.
        action = cpdb.begin_action(
            actor=str(op.name or "") or "operator", actor_role="superadmin",
            action=f"start node {kind}" if req.run else "stop node work",
            reason=(f"services={req.services or 'all'}" if kind == "migrate"
                    else f"seed domain={(req.seed or {}).get('confirm_domain', '')}"),
            target=f"account {account_id}", params={"run": req.run, "kind": kind},
            account_id=account_id)
        with cpdb.rw() as conn:
            conn.execute(
                "INSERT INTO node_directives (account_id, run, services, "
                "kind, seed_body, updated_at, updated_by) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(account_id) DO UPDATE SET run=excluded.run, "
                "services=excluded.services, kind=excluded.kind, "
                "seed_body=excluded.seed_body, updated_at=excluded.updated_at, "
                "updated_by=excluded.updated_by",
                (account_id, 1 if req.run else 0, req.services[:200], kind,
                 seed_body_json,
                 time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                 str(op.name or "")[:200]))
        cpdb.finish_action(action, "ok", "")
        return {"accountId": account_id, "run": req.run, "kind": kind,
                "services": req.services}
    return await core._off_loop(_write)


@app.delete("/api/v2/nodes/{node_id}")
async def forget_node(node_id: str, op: core.Operator = core.Depends(core.operator)):
    """Forget an offline machine (the Nodes page's Forget button). An online one is refused."""
    core.require_login(op)
    core.require_superadmin(op)

    def _do() -> dict:
        r = cpdb.forget_node(node_id)
        if r == "unknown":
            raise core.HTTPException(404, f"no machine called {node_id!r} has checked in")
        if r == "online":
            raise core.HTTPException(409, f"{node_id} is online; turn off 'takes work' to exclude it instead")
        return {"nodeId": node_id, "forgotten": True}
    return await core._off_loop(_do)


@app.post("/api/v2/nodes/takes-work")
async def set_node_takes_work(req: core.NodeWorkFlag,
                              op: core.Operator = core.Depends(core.operator)):
    """Include or exclude one machine from the work.

    Still nothing pushed: this sets a flag the node reads on its next poll,
    the same way the tenant-level directive works. Excluding a machine
    therefore takes effect within a poll, and a node already migrating a
    user finishes that user first -- stopping mid-user strands a mailbox.
    """
    core.require_login(op)
    core.require_superadmin(op)

    def _write() -> dict:
        with cpdb.rw() as conn:
            cur = conn.execute(
                "UPDATE fleet_nodes SET takes_work=? WHERE node_id=?",
                (1 if req.takes_work else 0, req.node_id))
            if cur.rowcount == 0:
                raise core.HTTPException(404, f"no machine called {req.node_id!r} "
                                         "has checked in")
        return {"nodeId": req.node_id, "takesWork": req.takes_work}
    return await core._off_loop(_write)


@app.get("/api/v2/deadman/status")
async def deadman_status(op: core.Operator = core.Depends(core.operator)):
    """The countdown, and every signal feeding it.

    Superadmin-only: it lists the paths that would be destroyed and how long
    is left, which is a map of where the credentials are and when nobody is
    watching them.
    """
    core.require_login(op)
    core.require_superadmin(op)

    def _read() -> dict:
        import deadman
        cfg = deadman.load()
        sig = deadman.signals()
        seen, why = deadman.last_seen(cfg)
        ok, state = deadman.armed()
        days = float(cfg.get("days") or 0)
        age = (time.time() - seen) if seen else None
        return {
            "armed": ok, "state": state, "days": days,
            "signals": {k: (None if not v else round(time.time() - v))
                        for k, v in sig.items()},
            "newestSignal": why if seen else "",
            "secondsSinceSeen": None if age is None else round(age),
            "secondsRemaining": (None if (age is None or not days)
                                 else round(days * 86400 - age)),
            "targets": deadman.targets(cfg),
            "requireCheckin": bool(cfg.get("require_checkin")),
            "emailConfigured": bool(
                deadman._email_config().get("DEADMAN_EMAIL_TO")),
            # Whether an authenticator has been admitted. A boolean, never
            # the seed -- this is the one read on the page that loads
            # automatically, and the seed must not ride along with it.
            "enrolled": core._checkin_enrolled(),
        }
    return await core._off_loop(_read)


@app.get("/api/v2/mfa/code")
async def mfa_code(email: str = "", op: core.Operator = core.Depends(core.operator)):
    """The current authenticator code for an account we hold a seed for.

    Superadmin-only. This is the second factor for an account that can
    administer a Google tenant -- handing it to any signed-in caller would
    make the session cookie sufficient for both factors.

    Returns the seconds remaining as well as the code, because a code with
    two seconds left will be rejected by the time it is typed, and a UI that
    cannot say so invites exactly that.
    """
    core.require_login(op)
    core.require_superadmin(op)

    def _read() -> dict:
        import totp
        known = sorted(totp.load_secrets())
        who = (email or "").strip().lower()
        if not who:
            return {"accounts": known, "code": "", "secondsRemaining": 0,
                    "email": ""}
        got = totp.code_for(who)
        if not got:
            return {"accounts": known, "code": "", "secondsRemaining": 0,
                    "email": who, "error": f"no authenticator seed stored for {who}"}
        code, left = got
        return {"accounts": known, "email": who, "code": code,
                "secondsRemaining": left, "period": totp.PERIOD}
    return await core._off_loop(_read)


@app.get("/api/v2/mfa/qr")
async def mfa_qr(email: str = "", op: core.Operator = core.Depends(core.operator)):
    """The QR and setup key to sync a phone with an EXISTING seed.

    Superadmin-only, like the code itself: the otpauth URI carries the
    secret, so this is the second factor in scannable form.

    Never creates a seed. A QR request is a read; minting a second factor as
    a side effect of someone clicking "show QR" -- one they would then
    assume had existed all along -- is the kind of surprise that has no place
    anywhere near the account that arms the wipe switch.
    """
    core.require_login(op)
    core.require_superadmin(op)
    # Reading the QR is how a SECOND phone gets the seed, so for the
    # check-in account it is an admission like any other.
    core._refuse_new_authenticator(email)

    def _read() -> dict:
        import totp
        got = totp.qr_for((email or "").strip().lower())
        if not got:
            return {"error": f"no authenticator seed stored for {email}"}
        return got
    return await core._off_loop(_read)


@app.post("/api/v2/mfa/secret")
async def mfa_store_secret(req: core.TotpSecret, op: core.Operator = core.Depends(core.operator)):
    """Store an account's authenticator seed.

    Audited without the secret in it: the point of the record is that
    somebody added a second factor to the machine, not what it was.
    """
    core.require_login(op)
    core.require_superadmin(op)
    # Writing over the check-in seed retires the phone that holds the
    # current one -- the machine would then wipe itself on schedule because
    # the codes stopped matching.
    core._refuse_new_authenticator(req.email)

    def _write() -> dict:
        import totp
        try:
            totp.save_secret(req.email, req.secret)
        except Exception as exc:      # noqa: BLE001
            raise core.HTTPException(400, f"that does not look like a valid "
                                     f"authenticator secret: {str(exc)[:120]}") from exc
        action = cpdb.begin_action(
            actor=str(op.name or "") or "operator", actor_role="superadmin",
            action="store an authenticator seed",
            reason="enables unattended sign-in for this account",
            target=req.email, params={}, account_id=None)
        cpdb.finish_action(action, "ok", "")
        code, left = totp.code_for(req.email)
        return {"ok": True, "email": req.email, "code": code,
                "secondsRemaining": left}
    return await core._off_loop(_write)


@app.post("/api/v2/deadman/touch")
async def deadman_touch(op: core.Operator = core.Depends(core.operator)):
    """I am here. Reset the countdown.

    Needed because the web-UI signal reads the newest SESSION, and a session
    is created at sign-in, not on every request. Someone already signed in
    could therefore watch the countdown page tick to zero and be destroyed
    by the automation while looking straight at it -- which is the single
    worst failure this feature could have.

    A deliberate act rather than a side effect of loading the page: a
    forgotten open tab should not keep a dead man switch alive forever,
    which is exactly what "any page view resets it" would mean.
    """
    core.require_login(op)
    core.require_superadmin(op)

    def _touch() -> dict:
        import deadman
        deadman.main(["--touch"])
        seen, why = deadman.last_seen(deadman.load())
        return {"ok": True, "newestSignal": why,
                "secondsSinceSeen": round(time.time() - seen) if seen else None}
    return await core._off_loop(_touch)


@app.get("/api/v2/deadman/enrol")
async def deadman_enrol(op: core.Operator = core.Depends(core.operator)):
    """The QR and setup key for the check-in account.

    Superadmin-only, and not fetched unless asked for: this returns the
    SEED, and a page that renders it on every load leaves the second factor
    for the wipe switch sitting on any screen left open.

    Re-enrolling returns the existing seed rather than a new one. Rotating
    it silently would leave the phone holding the old one, and the machine
    would then wipe itself on schedule because the codes stopped matching --
    which is the worst possible way for an enrolment bug to show up.
    """
    core.require_login(op)
    core.require_superadmin(op)
    core._refuse_new_authenticator()

    def _read() -> dict:
        import totp
        return totp.enrol(core.CHECKIN_ACCOUNT)
    return await core._off_loop(_read)


@app.post("/api/v2/deadman/checkin")
async def deadman_checkin(req: core.CheckinRequest, op: core.Operator = core.Depends(core.operator)):
    """Prove you are alive by typing a current 2-Step code.

    The difference between this and /touch is the whole reason a 12-hour
    deadline is defensible. /touch is a button: anything holding a
    superadmin session can press it, including automation that outlives its
    owner. This needs the second factor, so it is evidence about a PERSON,
    not about the machine still being in use.

    The code is not logged anywhere -- not in the audit trail, not in the
    switch's own log, which records only which account matched.
    """
    core.require_login(op)
    core.require_superadmin(op)

    def _checkin() -> dict:
        import deadman
        ok, who = deadman.record_checkin(req.code, req.email)
        if not ok:
            # 200 with ok=false, deliberately: a 401 here would be
            # indistinguishable from the session having expired, and the one
            # thing this form must never do is tell somebody their check-in
            # failed for a reason they cannot act on.
            return {"ok": False, "error": who}
        seen, why = deadman.last_seen(deadman.load())
        return {"ok": True, "account": who, "newestSignal": why,
                "secondsSinceSeen": round(time.time() - seen) if seen else 0}
    return await core._off_loop(_checkin)


@app.post("/api/v2/deadman/wipe")
async def deadman_wipe_now(req: core.WipeNowRequest,
                           op: core.Operator = core.Depends(core.operator)):
    """Destroy the credentials and tenant data NOW.

    The reason this button exists: the automatic timer is for when nobody
    CAN press it. If the owner is present and wants the material gone -- a
    stolen laptop, a co-administrator who should no longer have root -- then
    waiting out a deadline is the wrong behaviour, and so is making them
    find an SSH client.

    Gated on typing the word, not on a checkbox. This is irreversible, it
    takes out live tenants' credentials, and the audit row is written BEFORE
    the deletion so the record survives the thing it records.
    """
    core.require_login(op)
    core.require_superadmin(op)
    if req.confirm != "WIPE":
        raise core.HTTPException(400, "type WIPE to confirm -- this is permanent")

    def _fire() -> dict:
        import deadman
        action = cpdb.begin_action(
            actor=str(op.name or "") or "operator", actor_role="superadmin",
            action="dead man switch: wipe now",
            reason=req.reason[:300] or "no reason given",
            target="credentials and tenant data", params={}, account_id=None)
        cfg = deadman.load()
        deadman.notify("[Bitport] wiped on request",
                       f"{op.name or 'an operator'} triggered an immediate "
                       f"wipe. Reason: {req.reason or 'none given'}")
        removed = deadman.wipe(cfg, dry=False)
        try:
            cpdb.finish_action(action, "ok", "; ".join(removed)[:500])
        except Exception:      # noqa: BLE001 - the ledger may be gone now
            logging.getLogger(core.__name__).debug("ignored an error", exc_info=True)
        return {"ok": True, "removed": removed}
    return await core._off_loop(_fire)


@app.post("/api/v2/fleet/heartbeat")
async def heartbeat(hb: core.Heartbeat, _: None = core.Depends(core.node_auth)):
    """A node reports its health and the job it is running; pushed to every open dashboard."""
    await core._off_loop(cpdb.upsert_node, hb.node_id,
                    **hb.model_dump(exclude={"node_id"}))
    await core.HUB.broadcast(core._envelope("NODE_HEARTBEAT", hb.model_dump()))
    return {"ok": True}
