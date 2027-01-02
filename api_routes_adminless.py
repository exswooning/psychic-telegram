"""Adminless source: each user signs in once (moved out of api_server.py by concern, 16 Dec 2026).

Handlers only: their helpers, request models and state stay in api_server and every one of its names is reached through `core`, so a test
that monkeypatches api_server still reaches them. Imported by api_server where this section was."""
from __future__ import annotations

import accounts_auth
import control_plane_db as cpdb
import job_admission
import json
import os
import re
import sqlite3
import subprocess
import time

import api_server as core

app = core.app


@app.get("/api/v2/signin")
async def user_signin_start(request: core.Request, account: int, u: str = ""):
    """The link each source user opens: straight on to Google's sign-in for this migration's sign-in app."""
    from fastapi.responses import RedirectResponse
    import user_signin

    def work():
        import domain_guard
        s = core.Settings(account_id=account)
        if s.source_auth != "user" or domain_guard.finished(account_id=account):      # finished: nothing more is read there
            return None
        cfg = user_signin._client(s)
        redirect = user_signin._redirect(cfg)
        if core._local_host(redirect) and not core._local_host(request.headers.get("host", "")):
            # Google would send this person back to localhost -- their own computer -- and the sign-in would be lost
            # (adminless test, 15 Dec 2026). Say so before they sign in, not after.
            return "local"
        return user_signin.start(s, cfg, redirect, u)
    try:
        got = await core._off_loop(work)
    except Exception as exc:          # noqa: BLE001 - no account, no app: the same plain answer
        core.log.warning("a sign-in link could not be opened: account %s: %r", account, exc)
        got = None
    if got == "local":
        return core._signin_page("Not ready yet", "This sign-in link is not set up for use from other computers yet. "
                            "Ask whoever sent it to finish setting it up, then open it again.", 409)
    if not got:
        return core._signin_page("Link not active", "This sign-in link is not active. Ask whoever sent it for a new one.", 404)
    url, state, verifier = got
    if len(core._SIGNIN_PENDING) > 5000:
        core._SIGNIN_PENDING.clear()
    core._SIGNIN_PENDING[state] = (account, verifier)
    return RedirectResponse(url, status_code=302)


@app.get("/api/v2/signin/callback")
@app.get("/oauth/user-callback")
async def user_signin_callback(state: str = "", code: str = "", error: str = ""):
    """Where Google sends a person back after their one-click sign-in (adminless source): keeps their token and shows a plain done page."""
    import html as _html
    import user_signin
    got = core._SIGNIN_PENDING.pop(state, None)
    if error:
        return core._signin_page("Not connected", "You did not allow access, so nothing was connected. "
                            "Open your link again whenever you are ready.")
    if not got or not code:
        return core._signin_page("Link expired", "Open your link again.", 400)
    account, verifier = got

    def work():
        s = core.Settings(account_id=account)
        cfg = user_signin._client(s)
        return user_signin.finish(s, cfg, user_signin._redirect(cfg), code, verifier)
    try:
        who = await core._off_loop(work)
    except PermissionError as exc:      # something the person can put right, said to them
        return core._signin_page("Not connected", _html.escape(str(exc)[:300]), 400)
    except Exception as exc:          # noqa: BLE001 - nothing they can do about it: the reason is for the operator
        core.log.warning("adminless sign-in failed: account %s: %s", account, exc)
        return core._signin_page("Not connected", "Something is not right on our side. Tell whoever sent you this link; "
                                 "there is nothing else you need to do.", 502)
    core.log.info("adminless sign-in: account %s, %s", account, who)
    return core._signin_page("Done, thank you", f"{_html.escape(who)} is connected. "
                        "You can close this page; nothing else is needed from you.")


@app.get("/api/v2/signins")
async def adminless_signins(account_id: int | None = None, check: bool = False, op: core.Operator = core.Depends(core.operator)):
    """For the operator: whether this migration's source is adminless, the return address its sign-in app needs, the link to
    send, who has signed in and who has not. `check` also asks Google whether each kept sign-in still works (a person can
    withdraw it), which of its services are switched off in the app's Cloud project and which none of them has there."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)

    def work():
        import user_signin
        s = core.Settings(account_id=aid)
        about = {"adminless": s.source_auth == "user", "domain": s.source_domain, "returnAddress": user_signin.return_address()}
        if not about["adminless"]:
            return about
        if check:
            import readiness
            works = [who for who, (bad, _) in user_signin.tried(s).items() if bad == ""]
            about["off"] = [r["detail"] for r in readiness.app_services(s, works) if r["ok"] is False or r.get("none")]
        rows, known = user_signin.everybody(s, fresh=check)
        rows = [{**r, "link": user_signin.link(s, r["user"])} for r in rows]
        return {**about, "link": user_signin.link(s), "people": rows, "signedIn": sum(r["signedIn"] for r in rows),
                "everybody": known,      # False: Google does not say who else has an account there
                "running": any(r.get("account_id") == aid for r in job_admission.list_active()),
                # The sign-in app sends people back to localhost: only this computer can sign in, until a file made with
                # the return address is uploaded.
                "localOnly": core._local_host(user_signin._redirect(user_signin._client(s)))}
    return await core._off_loop(work)


@app.put("/api/v2/signins/client")
async def adminless_client(body: dict, account_id: int | None = None, domain: str = "",
                           op: core.Operator = core.Depends(core.operator)):
    """Make this migration adminless: keep the source organisation's own sign-in app (the OAuth client JSON from its
    Google Cloud project), mode 0600 beside the account's keys, and the old Workspace's `domain`: only its people may sign
    in, and no administrator's sign-in tells it here (lesson 234). Refused while a job runs for the account."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)
    import user_signin
    why = user_signin.check_client(body)
    if why:
        raise core.HTTPException(400, why)

    def work():
        import job_admission
        if any(r.get("account_id") == aid for r in job_admission.list_active()):
            raise core.HTTPException(409, "a job is running for this migration; upload the sign-in app when it is idle")
        s = core.Settings(account_id=aid)
        keys = os.path.dirname(s.target_sa_key or "")
        if not keys or not os.path.isdir(keys):
            raise core.HTTPException(409, "Connect the new Workspace first.")
        old = domain.strip().lower().rpartition("@")[2] or s.source_domain
        if not re.fullmatch(r"([a-z0-9-]+\.)+[a-z0-9-]{2,}", old):
            raise core.HTTPException(400, "Type the domain of the old Workspace, like company.com.")
        if old == s.target_domain.lower():
            raise core.HTTPException(409, f"{old} is the new Workspace. Type the domain of the old one.")
        if old != s.source_domain:
            if os.path.isfile(s.source_sa_key or ""):      # the file: its path is on record for every migration from the start
                raise core.HTTPException(409, f"{s.source_domain} is already connected as the old Workspace, by its administrator.")
            accounts_auth.update_tenant_config(aid, "source", domain=old)
        path = os.path.join(keys, user_signin.CLIENT_FILE)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(body, fh)
        return {"ok": True, "link": user_signin.link(core.Settings(account_id=aid))}
    return await core._off_loop(work)


def _status(aid: int, d) -> dict:
    """status_view's answer for one migration, from its ledger `d` (the Migration page's and the client link's)."""
    import catch_up
    import cutover
    import follow_ons
    import lifecycle
    import mirror_scheduler
    import parity_gate
    import run_watch
    import status_view

    def domain(side: str) -> str:
        return (accounts_auth.get_tenant_config(aid, side) or {}).get("domain") or ""
    try:
        gate = json.loads((parity_gate.HERE / "logs" / "reports" / str(aid) / "parity-gate-latest.json").read_text())
    except (OSError, ValueError):
        gate = None          # never gated: the page keeps its spot-check stage
    source, target = domain("source"), domain("target")
    # The new Workspace on a subdomain of the old one's domain (i.x.com for x.com) is waiting to take that domain over.
    # A switch re-points both, so afterwards only its record says it happened.
    switched = cutover.switch(aid)
    switch = "done" if switched and switched["appliedAt"] else "due" if switched or (
        source and target.endswith("." + source)) else None
    approved = lifecycle.state(aid).get("approved_at")
    view = status_view.build(d, runs=run_watch.list_runs(aid, limit=60), approved_at=approved, domains=(source, target), gate=gate,
                             active=bool(core._account_jobs(aid)) or any(r["account_id"] == aid for r in follow_ons.pending()),
                             switch=switch)
    view["attention"] += [{"user": i["title"], "note": i["summary"], "who": "Needs you"} for i in run_watch.waiting_for_a_person(aid)]
    if not view["running"] and not switched and not approved and cutover._migrated(aid) and catch_up.undecided(aid) \
            and not mirror_scheduler.get_settings(aid)["enabled"]:
        view["attention"].append({"user": "What is new in the old Workspace is not brought over by itself", "who": "Needs you", "note":
                                  "People keep working there until the domain switch. Choose how often Bitport brings over what is new: "
                                  "every half hour suits most. If nobody uses the old Workspace any more, save Off.", "tab": "migrate"})
    if view["running"] and view["accounts"]["moved"] < view["accounts"]["total"]:
        import estimate
        view["hoursLeft"] = estimate.hours_left(estimate.for_account(aid, core._account_db_path(aid)), view["counts"])
    return view


@app.get("/api/v2/status")
async def migration_status(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """Where this migration stands, in plain words (status_view.py). Anyone who may see the migration gets the progress; a
    superadmin also gets `internal` -- running jobs, the daily-limit schedule and open incidents -- which says HOW the work is
    done and is never sent to a client."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)
    path = core._account_db_path(aid)
    if not path or not os.path.isfile(path):
        raise core.HTTPException(404, "this migration has no ledger yet")

    def work() -> dict:
        import cap_schedule
        import run_watch
        from db import MigrationDB
        d = MigrationDB(path)
        try:
            out = {**_status(aid, d), "client": accounts_auth.client_name(accounts_auth.get_account(aid))}
            if op.is_superadmin:
                out["internal"] = {
                    "jobs": [{"name": j.get("job_name"), "pid": j.get("pid"), "startedAt": j.get("started_at")}
                             for j in core._account_jobs(aid)],
                    "capSchedule": cap_schedule.view(d),
                    "incidents": [{"id": i.get("id"), "kind": i.get("kind"), "title": i.get("title"),
                                   "severity": i.get("severity"), "status": i.get("status")}
                                  for st in ("open", "acknowledged")
                                  for i in run_watch.list_incidents(st, account_id=aid, limit=20)]}
            return out
        finally:
            d.close()
    return await core._off_loop(work)


@app.get("/api/v2/estimate")
async def migration_estimate(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """How long migrating this source would take, before anything moves: the newest source scan at the rates this box
    has measured on its own finished migrations and imports (estimate.py). {"scan": null} before a scan."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)
    import estimate
    return await core._off_loop(estimate.for_account, aid, core._account_db_path(aid))


@app.get("/api/v2/client-link")
async def client_link_list(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """The migration's client status links that are on (client_link.py): when and by whom each was made. A link itself
    is shown only once, when it is made."""
    core.require_admin(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)
    import client_link
    return {"accountId": aid, "links": await core._off_loop(client_link.links, aid)}


@app.post("/api/v2/client-link")
async def client_link_make(body: core.ClientLinkAction, op: core.Operator = core.Depends(core.operator)):
    """Make a read-only status link for the client: the migration's progress in plain words, with no account, no
    addresses and no technical detail. The link is in this answer only -- never in the audit log or the broadcast."""
    aid = core._resolve_account(body, op)
    import client_link
    made: dict = {}

    def _make() -> tuple[bool, str]:
        made["url"] = client_link.url(client_link.create(aid, op.name))
        return True, f"client status link made for account {aid}"
    resp = await core._gated(op, "client_link.create", body, f"account:{aid}", _make)
    return core.JSONResponse({**json.loads(resp.body), **made})


@app.post("/api/v2/client-link/revoke")
async def client_link_revoke(body: core.ClientLinkAction, op: core.Operator = core.Depends(core.operator)):
    """Turn off every client status link of the migration."""
    aid = core._resolve_account(body, op)
    import client_link

    def _off() -> tuple[bool, str]:
        return True, f"{client_link.revoke(aid)} client status link(s) turned off for account {aid}"
    return await core._gated(op, "client_link.revoke", body, f"account:{aid}", _off)


@app.get("/api/v2/client-status/{token}")
async def client_status_page(token: str):
    """The client's read-only status page, opened with no Bitport account: the token stands in for one (see
    client_link.py and tests/test_endpoints_require_auth.PUBLIC)."""
    import client_link
    from db import MigrationDB

    def work() -> tuple[int, str]:
        aid = client_link.account_for(token)
        path = core._account_db_path(aid) if aid else None
        if not path or not os.path.isfile(path):
            return 404, client_link.page(None)
        d = MigrationDB(path)
        try:
            return 200, client_link.page(_status(aid, d))
        finally:
            d.close()
    code, text = await core._off_loop(work)
    return core.HTMLResponse(text, status_code=code, headers={
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'"})


@app.get("/api/v2/cap-schedule")
async def cap_schedule_view(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """The daily-limit schedule of one account: its batches, whether it sleeps or is paused, and what the last 24 h
    already copied."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)
    import cap_schedule
    from db import MigrationDB
    path = core._account_db_path(aid)
    if not path or not os.path.isfile(path):
        return {"batches": [], "paused": False, "wakeAt": None, "completeAt": None, "options": {}}
    d = MigrationDB(path)
    try:
        return await core._off_loop(cap_schedule.view, d)
    finally:
        d.close()


@app.post("/api/v2/cap-schedule")
async def cap_schedule_run(body: core.CapScheduleAction, op: core.Operator = core.Depends(core.operator)):
    """Make, pause, resume or clear the plan. `plan` cuts the users still not DONE into batches sized to the daily
    budget (largest first, from the source scan) and replaces every batch not yet started."""
    aid = core._resolve_account(body, op)

    def _go() -> tuple[bool, str]:
        import cap_schedule
        from datetime import datetime, timezone
        from db import MigrationDB
        path = core._account_db_path(aid)
        if not path or not os.path.isfile(path):
            return False, "this account has no ledger yet"
        d = MigrationDB(path)
        try:
            cap_schedule.ensure_tables(d)
            if body.action == "pause" or body.action == "resume":
                cap_schedule.set_paused(d, body.action == "pause")
                return True, "the schedule is paused" if body.action == "pause" else "the schedule is running"
            if body.action == "clear":
                return True, f"{cap_schedule.clear(d)} batch(es) not yet started were removed"
            users = body.users or cap_schedule.pending_users(d)
            if not users:
                return False, "every user is DONE: nothing to plan"
            budget = int((body.daily_gb or cap_schedule.DEFAULT_DAILY_GB) * 1024 ** 3)
            sizes, scanned = cap_schedule.user_sizes(d, users)
            batches = cap_schedule.plan_batches(sizes, budget)
            cap_schedule.save_plan(d, batches, sizes, {"user_workers": body.user_workers,
                                                       "drive_file_workers": body.drive_file_workers,
                                                       "sleep_services": body.sleep_services})
            now = datetime.now(timezone.utc)
            waits = ""
            if body.wait_for_window and cap_schedule.copied_bytes_24h(d, now) >= 0.9 * budget:
                wake = cap_schedule.wake_time(cap_schedule.copies_in_window(d, now), now)
                cap_schedule.set_first_wake(d, wake)
                waits = f"; the last 24 h already used the allowance, so the first batch starts {cap_schedule.iso(wake)}"
            cap_schedule.set_paused(d, False)
            return True, (f"{len(batches)} batch(es) for {len(users)} users, {scanned} sized by the source scan"
                          f" (budget {budget / 1024 ** 3:.0f} GB a day){waits}")
        finally:
            d.close()
    return await core._gated(op, f"cap_schedule.{body.action}", body, f"account:{aid}", _go)


@app.post("/api/v2/final-checks")
async def final_checks_start(body: core.StartFinalChecks, op: core.Operator = core.Depends(core.operator)):
    """The checks after a migration as one resumable workflow (final_checks.py): Delta, Google's import catch-up, held
    link mail cleared, full one-to-one check, duplicate purge, tally, gate, re-check, gate again. It is not a job itself:
    each step's job takes this account's slot as the API would, and a second start while it runs is refused. Started
    again after it stopped, it resumes at the first step not done."""
    account_id = core._resolve_account(body, op)

    def go():
        import final_checks
        import user_signin
        from config import Settings
        settings = Settings(account_id=account_id)
        db_path = settings.db_path
        if why := user_signin.nobody(settings):
            return False, f"Not started: {why}."
        pid = final_checks.running(db_path)
        if pid:
            return False, f"the final checks are already running (pid {pid})"
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        log = os.path.join(core.HERE, "logs", "jobs", str(account_id), "runs", f"final-checks.{stamp}.log")
        os.makedirs(os.path.dirname(log), exist_ok=True)
        with open(log, "a") as out:
            p = subprocess.Popen([core.PY, "final_checks.py", "--account-id", str(account_id)], cwd=core.HERE,
                                 env={**os.environ, "MIGRATION_DB": db_path}, stdout=out, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
        return True, f"final checks started pid {p.pid}; they resume where they stopped if started again"
    return await core._gated(op, "final-checks.start", body, str(account_id), go)


@app.post("/api/v2/migrate/delta")
async def migrate_delta(body: core.StartDelta, op: core.Operator = core.Depends(core.operator)):
    """Run the catch-up pass, now or once at a set time (`run_at`).

    Goes through job_admission like migrate does -- it is the same engine
    against the same tenant, so it consumes the same memory and must count
    against the same cap. Treating it as "lighter" because it usually moves
    less would let it run alongside a full migration and halve both.
    """
    # The migration being looked at, not the operator's own account. Built
    # from op.account_id, the button on account 7's page ran a delta for
    # whoever was signed in: a superadmin pressing it created and migrated
    # into an empty account of their own, reported success, and left the
    # migration on screen untouched. Authorised the same way repair is.
    account_id = core._resolve_account(body, op)
    target = ",".join(body.users) if body.users else "ALL"
    if body.run_at:
        import scheduled_runs
        try:
            when = scheduled_runs.chosen_time(body.run_at)
        except ValueError as exc:
            raise core.HTTPException(400, str(exc)) from exc
        later = {**body.model_dump(exclude={"run_at"}), "account_id": account_id, "kind": "delta"}

        def keep() -> tuple[bool, str]:
            scheduled_runs.add(account_id, when, later, op.name)
            return True, f"set to start at {when}"
        return await core._gated(op, "migrate.delta.schedule", body, target, keep)
    if body.days is None:
        import catch_up
        body.days = await core._off_loop(catch_up.window_days, account_id)

    from config import Settings
    mode = body.mail_mode or ("split" if "gmail" in core._expand_all(body.services) else "engine")
    then = ["dms"] if body.catch_up and mode == "split" and not body.final else None
    if core._adminless(account_id):      # no import there: every email goes with the Delta, and the check follows it directly
        mode, then = "engine", then and [core._tally_follow("verify-after-dms", body.users or None)]
    services, env, ordered = core._mail_plan(body.services, mode, Settings(account_id=account_id).rewrite_drive_links)
    if body.final:
        env = {**(env if env is not None else os.environ), "MAIL_GAP_FINAL": "1"}
    argv = ([core.PY, "main.py"] + core._account_argv(account_id)
            + ["delta", "--services", ",".join(services),
               "--days", str(body.days)])
    if ordered:
        argv.append("--ordered")
    for u in body.users:
        argv += ["--user", u]
    return await core._gated(op, "migrate.delta", body, target,
                        lambda: core._run_admitted(argv, account_id, "delta", env=env, then=then))


@app.post("/api/v2/seed/trim-filler")
async def seed_trim_filler(body: core.TrimFillerRequest, op: core.Operator = core.Depends(core.operator)):
    """Delete filler from accounts that are over their share of the pool.

    The same gates as a seed -- typed domain, sandbox declaration, seeding
    enabled on the account -- because it is a delete. It PREVIEWS unless
    `apply` is set: the job reports what it would remove and removes nothing.
    Launched from here rather than webui.py so it can run beside a fill
    without restarting the process that owns it.
    """
    account_id = core._resolve_account(body, op)

    def _go() -> tuple[bool, str]:
        import webui
        if not webui._seed_ok(account_id):
            return False, "seeding is not enabled on this account"
        argv, env, err = webui.seed_argv(
            {"confirm_domain": body.confirm_domain, "trim_filler": True,
             "trim_apply": body.apply, "users": body.users}, account_id)
        if err:
            return False, err
        # _start_admitted runs from the repo root; the seeder lives beside its
        # own modules.
        argv[1] = os.path.join(core.HERE, "data-generator", argv[1])
        return core._run_admitted(argv, account_id, "trim-filler", env=env)
    return await core._gated(op, "seed.trim_filler." + ("apply" if body.apply else "preview"), body,
                        body.confirm_domain, _go)


@app.get("/api/v2/seed/trim-filler/status")
async def seed_trim_filler_status(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """How the last trim (preview or delete) went, and whether one is running."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"hasRun": False, "running": False, "mode": None, "done": 0, "total": 0,
                "affected": [], "summary": None, "lines": []}
    core._require_account_access(aid, op)
    return await core._off_loop(core._trim_status, aid)


@app.get("/api/v2/jobs/completed")
async def jobs_completed(op: core.Operator = core.Depends(core.operator)):
    """Finished runs. A superadmin sees every account's -- they watch other
    accounts' jobs run, and what those jobs did must not vanish from the same
    page when they end. Anyone else sees their own account's."""
    core.require_login(op)
    if op.is_superadmin:
        return {"jobs": await core._off_loop(core._completed_across, None)}
    return {"jobs": await core._off_loop(core._completed_across, [op.account_id] if op.account_id else [])}


@app.get("/api/v2/jobs/history")
async def jobs_history(run: str, account_id: int, op: core.Operator = core.Depends(core.operator)):
    """One archived run, with its transcript, for the account that ran it."""
    core.require_login(op)
    core._require_account_access(account_id, op)

    def _load():
        import webui
        if run.startswith("repair-") and run[7:].isdigit():
            found = core._repair_runs_as_jobs(account_id, int(run[7:]))
            return found[0] if found else None
        return webui.load_job_archive(account_id, run)     # validates `run` against its own pattern
    return {"result": await core._off_loop(_load)}


@app.post("/api/v2/jobs/{pid}/stop")
async def job_stop(pid: int, body: core.JobSignal, op: core.Operator = core.Depends(core.operator)):
    # The second Stop forces whoever sends it: the first one is remembered on the
    # job's admission row, not in one page's memory -- a reload or another browser
    # used to send a second polite stop to a run that had ignored the first.
    """Stop a running job: the first press asks it to finish the item in hand and stop (SIGINT); a second press forces it."""
    force = body.force or await core._off_loop(job_admission.stop_asked, pid)

    def _mine(owner: int | None) -> bool:
        if owner is None:      # a job with no account: the box's own
            return op.is_superadmin or op.account_id is None
        try:
            core._require_account_access(owner, op)
        except core.HTTPException:
            return False
        return True

    def _stop() -> tuple[bool, str]:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:      # it ended on its own: say so, not a 500 (a. -> b., 18 Nov 2026)
            return False, f"pid {pid} has already exited"
        import webui
        refused = webui.stoppable_by(pid, _mine)
        if refused:
            return False, refused
        if not force:
            # SIGINT, not SIGKILL: the engine handles it cooperatively, finishes
            # the item in flight and commits, so the ledger stays resumable.
            os.kill(pid, 2)
            job_admission.note_stop(pid)
            return True, f"SIGINT -> {pid}"
        # The second resort, for a run that took the interrupt and is still
        # going: the engine only looks at its stop flag between items, so one
        # file with a hundred slow grants keeps a "stopped" run alive for an
        # hour.
        os.kill(pid, 9)
        return True, f"SIGKILL -> {pid}" + ("" if body.force else " (second stop)")
    return await core._gated(op, "job.force-stop" if force else "job.stop",
                        body, str(pid), _stop)


@app.post("/api/v2/retry")
async def retry_item(body: core.RetryItem, op: core.Operator = core.Depends(core.operator)):
    """
    Retry one item by clearing its FAILED audit row, then running a delta
    pass scoped to that user. Delta is used rather than migrate because
    migrate skips any user already marked DONE -- the exact trap that made a
    previous re-run silently no-op.
    """
    def _retry() -> tuple[bool, str]:
        # audit_log lives in the SHARED control-plane db only for the
        # legacy account (account_id is None or 1, where that has always
        # been the same file) -- a real SaaS account's own audit_log is in
        # its own data/accounts/{id}/migration.db, a different file
        # entirely. cpdb.rw() always points at the shared file, so it is
        # only correct here when there is no account to scope to.
        if op.account_id is None:
            with cpdb.rw() as conn:
                n = conn.execute(
                    "DELETE FROM audit_log WHERE source_user=? AND item_id=? "
                    "AND status LIKE 'FAILED%'",
                    (body.source_user, body.item_id)).rowcount
        else:
            from config import Settings

            db_path = Settings(account_id=op.account_id).db_path
            conn = sqlite3.connect(db_path, timeout=30.0)
            try:
                conn.execute("PRAGMA busy_timeout=30000")
                n = conn.execute(
                    "DELETE FROM audit_log WHERE source_user=? AND item_id=? "
                    "AND status LIKE 'FAILED%'",
                    (body.source_user, body.item_id)).rowcount
                conn.commit()
            finally:
                conn.close()
        argv = ([core.PY, "main.py"] + core._account_argv(op.account_id)
                + ["delta", "--services", "drive", "--user", body.source_user])
        ok, detail = core._spawn(argv)
        return ok, f"cleared {n} failed row(s); {detail}"
    return await core._gated(op, "item.retry", body,
                        f"{body.source_user}:{body.item_id}", _retry)


@app.post("/api/v2/emergency/revert-public")
async def revert_public(body: core.RevertPublic, op: core.Operator = core.Depends(core.operator)):
    """
    The kill switch. Revokes every `anyone` grant on the chosen tenant.

    Typed confirmation on top of the Reason Code because this is the one
    action whose blast radius is every file in a tenant.
    """
    if body.confirm != "REVERT":
        raise core.HTTPException(400, "confirm must be the literal string REVERT")

    def _revert() -> tuple[bool, str]:
        script = os.path.join(core.HERE, "unpublish_target.py")
        if not os.path.isfile(script):
            return False, ("unpublish_target.py is not present on this node -- "
                           "cannot revert; run the ACL audit and clear by hand")
        return core._spawn([core.PY, script, "--tenant", body.tenant, "--yes"])
    return await core._gated(op, "acl.revert_public", body, body.tenant, _revert, extra_check=core.require_superadmin)
