"""Cloud provisioning, GCP/DWD teardown and the client-side handoff (moved out of api_server.py by concern, 16 Dec 2026).

Handlers only: their helpers, request models and state stay in api_server and every one of its names is reached through `core`, so a test
that monkeypatches api_server still reaches them. Imported by api_server where this section was."""
from __future__ import annotations

import accounts_auth
import job_admission
import json
import os
import sqlite3
import subprocess
import threading
import time

import api_server as core

app = core.app


@app.post("/api/v2/gcp/provision")
async def gcp_provision(body: core.StartProvisionGcp, op: core.Operator = core.Depends(core.operator)):
    """Create the Cloud side of both tenants from nothing (projects, APIs, service accounts, keys) with provision_gcp.py."""
    def _launch() -> tuple[bool, str]:
        out = core._gcp_state_path(op.account_id)
        argv = [core.PY, "provision_gcp.py",
                "--source-domain", body.source_domain,
                "--target-domain", body.target_domain, "--json"]
        if body.org_id:
            argv += ["--org-id", body.org_id]
        if body.dry_run:
            argv.append("--dry-run")
        if body.force:
            argv.append("--force")
        if op.account_id is not None:
            # --account-id: present in argv, not just used to pick the
            # output path, so the status endpoint's ps-grep can tell two
            # accounts' provisioning runs apart. --keys-dir: writes this
            # account's key files under its own keys/{id}/, matching where
            # accounts_auth.create_account already pointed its
            # tenant_configs rows, instead of the shared keys/ two-slot
            # default every account would otherwise collide on.
            argv += ["--account-id", str(op.account_id),
                     "--keys-dir", os.path.join("keys", str(op.account_id))]
        # Truncate first: a stale result from a previous run left on disk
        # would be served as this run's progress for as long as it takes
        # gcloud to produce the first byte.
        with open(out, "w", encoding="utf-8") as fh:
            json.dump({"running": True, "startedAt": time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, fh)
        err = os.path.join(os.path.dirname(out), "gcp-provision.err")
        with open(out + ".partial", "wb") as o, open(err, "wb") as e:
            proc = subprocess.Popen(argv, cwd=core.HERE, stdout=o, stderr=e,
                                    stdin=subprocess.DEVNULL,
                                    start_new_session=True)
        return True, (f"provisioning started pid {proc.pid}"
                      f"{' (dry run)' if body.dry_run else ''}")
    return await core._gated(op, "gcp.provision", body,
                        f"{body.source_domain}->{body.target_domain}", _launch)


@app.get("/api/v2/gcp/status")
async def gcp_status(op: core.Operator = core.Depends(core.operator)):
    """Progress of the most recent provisioning run.

    provision_gcp.py writes its JSON in one go at the end, so a run in
    flight has a `.partial` file that is not yet valid JSON. That is
    reported as running rather than as an error -- the alternative is a UI
    that flashes 'failed' for the whole minute a project takes to create.
    """
    # require_admin, not require_login: these keep the documented
    # X-Operator path working for an SSH-tunnel operator with no
    # SaaS account, while still refusing a caller presenting nothing
    # at all -- which is how the OAuth client id and this tenant's
    # granted scopes were readable from the public internet.
    core.require_reader(op)
    def _read() -> dict:
        needle = (f"--account-id {op.account_id}" if op.account_id is not None
                  else "provision_gcp.py")
        running = any("provision_gcp.py" in ln and needle in ln and "grep" not in ln
                      for ln in subprocess.run(
                          ["ps", "-eo", "args="], capture_output=True,
                          text=True).stdout.splitlines())
        partial = core._gcp_state_path(op.account_id) + ".partial"
        result = None
        for path in (partial, core._gcp_state_path(op.account_id)):
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict) and "sides" in data:
                    result = data
            except (OSError, ValueError):
                continue
        return {"running": running, "result": result}
    return await core._off_loop(_read)


@app.post("/api/v2/apis/enable")
async def apis_enable(body: core.WriteAction, op: core.Operator = core.Depends(core.operator)):
    """Turn on any Cloud API that is off, on both tenants.

    Separate from provisioning because it is the common repair: an existing
    deployment that gains a service (contacts, tasks, chat) needs the API
    switched on, and nothing else. Needs the service account to hold
    serviceusage.serviceUsageAdmin -- which provision_gcp grants, and
    which older hand-made projects will not have.
    """
    def _run() -> tuple[bool, str]:
        import ensure_apis
        from config import Settings

        # The caller's own projects. Bare Settings() enabled APIs on the
        # LEGACY tenant's project and reported success, leaving the
        # account's actual project untouched and still broken -- a write
        # aimed at the wrong tenant, reported as done.
        s = Settings(account_id=op.account_id)
        done, failed = [], []
        for tenant in ("source", "target"):
            res = ensure_apis.ensure(s, tenant, do_enable=True)
            for api, err in (res.get("enabled_now") or {}).items():
                (failed if err else done).append(f"{tenant}:{api}")
        if failed:
            return False, (f"enabled {len(done)}, could not enable: "
                           f"{', '.join(failed[:4])}")
        return True, (f"enabled {len(done)} API(s)" if done
                      else "nothing to do — all required APIs already on")
    return await core._gated(op, "apis.enable", body, "both tenants", _run)


@app.post("/api/v2/keys/restore")
async def restore_key(body: core.RestoreKey, op: core.Operator = core.Depends(core.operator)):
    """Put back the key most recently set aside for this slot. Live: setting up another
    pair on gorkhatweed's account moved its keys aside, and only a shell could put them
    back. Never over a key on file; the set-aside copy stays; readiness then asks Google."""
    core.require_admin(op)
    aid = core._resolve_account(body, op)

    def _put_back() -> tuple[bool, str]:
        import shutil
        cfg = accounts_auth.get_tenant_config(aid, body.side) or {}
        rel = cfg.get("sa_key_path") or os.path.join("keys", str(aid), f"{body.side}-sa.json")
        dest = rel if os.path.isabs(rel) else os.path.join(core.HERE, rel)
        if os.path.isfile(dest) and os.path.getsize(dest) > 0:
            return False, "a key is already on file for this side -- nothing to put back"
        found = []
        for name in os.listdir(os.path.dirname(dest)) if os.path.isdir(os.path.dirname(dest)) else []:
            m = core._SET_ASIDE.search(name)
            if name.startswith(os.path.basename(dest) + ".") and m:
                try:
                    with open(os.path.join(os.path.dirname(dest), name), encoding="utf-8") as fh:
                        k = json.load(fh)
                except (OSError, ValueError):
                    continue
                if k.get("private_key") and k.get("client_email"):
                    found.append((m.group(2), name, k.get("project_id")))
        if not found:
            return False, "no set-aside key for this side"
        when, name, project = max(found)
        shutil.copy2(os.path.join(os.path.dirname(dest), name), dest)
        os.chmod(dest, 0o600)
        return True, f"put back {name} (project {project}); readiness will confirm it with Google"
    return await core._gated(op, "keys.restore", body, f"account:{aid}:{body.side}", _put_back)


@app.post("/api/v2/full-setup/redo")
async def full_setup_redo(body: core.RedoFullSetup, op: core.Operator = core.Depends(core.operator)):
    """Run this side's setup again, in one click, with the admin login an earlier setup
    kept (admin_secrets, root-only) -- refused unless that login is on the domain set up
    in this slot now."""
    import admin_secrets
    core.require_admin(op)
    aid = core._resolve_account(body, op)
    cfg = accounts_auth.get_tenant_config(aid, body.side) or {}
    domain = (cfg.get("domain") or "").strip().lower()
    email, password = admin_secrets.teardown_login(aid, body.side)
    if not domain or not password or email.rsplit("@", 1)[-1].lower() != domain:
        raise core.HTTPException(409, f"no kept admin login for {domain or 'this slot'}; "
                                 "set it up from the Setup Wizard once")
    return await core.full_setup_start(core.StartFullSetup(
        reason=body.reason, side=body.side, domain=domain, admin_email=email,
        admin_password=password, account_id=aid, dry_run=False), op)


@app.post("/api/v2/full-setup/start")
async def full_setup_start(body: core.StartFullSetup, op: core.Operator = core.Depends(core.operator)):
    """Runs full_setup.py detached.

    Only works where THIS process runs: full_setup drives a real browser
    through dwd_helper and shells to gcloud, neither of which exist on the
    headless VPS this control plane usually runs on. It fails the same clean
    way provision_gcp already does there ("gcloud is not installed") rather
    than hanging -- so pointing the UI at a VPS-hosted control plane for this
    one action degrades to a clear error, not a stuck spinner.

    The password goes to the child process's environment via subprocess env=,
    never through a shell string, and is not present anywhere in this
    handler's own logging.
    """
    # Re-provisioning is the one destructive shape this endpoint has: it
    # abandons the current service account and client ID, so the delegation
    # in place stops applying until this run re-grants it. Typed
    # confirmation of the domain, on top of the Reason Code every write
    # carries -- the same gate reset-target uses, and for the same reason:
    # getting the wrong tenant here costs a working setup.
    if body.reprovision and body.confirm_domain.strip().lower() != body.domain.strip().lower():
        raise core.HTTPException(
            400, f"re-provisioning {body.domain} replaces its Cloud project, "
                 f"service account and client ID, and the delegation in place "
                 f"stops applying until this run re-grants it. Type the domain "
                 f"to confirm.")

    setup_account = core._resolve_account(body, op)

    def _launch() -> tuple[bool, str]:
        # Inlined rather than routed through _run_admitted: this launch's
        # Popen call is already bespoke (file-redirected output,
        # start_new_session=True), unlike migrate_start's plain PIPE case
        # that helper was written for -- forcing both through one shape
        # would cost more than it shares.
        admitted, admit_msg = job_admission.try_admit(setup_account, "full_setup")
        if not admitted:
            return False, admit_msg
        out = core._full_setup_state_path(body.side, setup_account)
        partial = out + ".partial"
        progress = out + ".progress"
        argv = [core.PY, "full_setup.py", "--side", body.side,
                "--domain", body.domain, "--admin", body.admin_email,
                "--progress-file", progress, "--json"]
        if body.org_id:
            argv += ["--org-id", body.org_id]
        if body.dry_run:
            argv.append("--dry-run")
        if body.reprovision:
            argv.append("--reprovision")
        if body.scopes:
            argv += ["--scopes", ",".join(body.scopes)]
        if body.seed and body.side == "source":
            argv += ["--seed", "--scale", body.seed_scale]
            if body.create_users:
                argv.append("--create-users")
        if body.provision_users and body.side == "target":
            argv.append("--provision-users")
        if setup_account is not None:
            # --account-id: makes the ps-grep in full_setup_status below
            # unambiguous between two accounts both setting up the same
            # side. --keys-dir: that account's own key files, matching
            # where its tenant_configs rows already point.
            argv += ["--account-id", str(setup_account),
                     "--keys-dir", os.path.join("keys", str(setup_account))]

        env = dict(os.environ)
        env["DWD_PASSWORD"] = body.admin_password
        import domain_guard
        # Never a government admin's password on this box (teardown is by hand there).
        if (body.keep_login and not body.dry_run and setup_account is not None
                and not domain_guard.is_government(body.domain)):
            import admin_secrets
            admin_secrets.save_teardown_login(setup_account, body.side, body.admin_email,
                                              body.admin_password)
        # Truncate any previous result first, same reasoning as gcp-provision:
        # a stale file would be served as this run's progress until gcloud
        # produces its first byte. A stale .progress is worse than a stale
        # result -- a leftover "97%, saving tenant configuration" from a
        # PRIOR run would render as this run's progress for the several
        # seconds before it writes its own first checkpoint.
        with open(out, "w", encoding="utf-8") as fh:
            json.dump({"running": True, "domain": body.domain.strip().lower()}, fh)
        try:
            os.remove(progress)
        except OSError:
            pass
        with open(partial, "wb") as o, \
             open(os.path.join(os.path.dirname(out), f"full-setup-{body.side}.err"), "wb") as e:
            proc = subprocess.Popen(argv, cwd=core.HERE, stdout=o, stderr=e,
                                    stdin=subprocess.DEVNULL, env=env,
                                    start_new_session=True)
        job_admission.record_pid(setup_account, "full_setup", proc.pid)      # no pid: reaped after 2 minutes (lesson 172)

        def _wait_then_release() -> None:
            proc.wait()
            # setup_account, not op.account_id: admitted under the tenant
            # being set up, so releasing the caller's slot would leave the
            # real one held forever and block every later job on it.
            job_admission.release(setup_account, "full_setup")
        threading.Thread(target=_wait_then_release, daemon=True).start()
        return True, f"full setup started pid {proc.pid} for {body.side}"
    # Target/domain names the tenant, never the password -- audited like
    # every other write, minus the one field that must not be recorded.
    return await core._gated(op, "full_setup.start", body,
                        f"{body.side}:{body.domain}", _launch)


@app.post("/api/v2/full-setup/stop")
async def full_setup_stop(body: core.StopFullSetup, op: core.Operator = core.Depends(core.operator)):
    """Kill this side's setup -- the browser and gcloud with it -- so it can be started
    again. A sign-in stuck on a challenge the server's browser cannot answer (Google
    asking it for a phone number) otherwise waits out its whole timeout."""
    core.require_admin(op)
    aid = core._resolve_account(body, op)

    def _stop() -> tuple[bool, str]:
        pid = core._full_setup_pid(body.side, aid)
        if pid is None:
            return False, f"no {body.side} setup is running"
        # start_new_session=True made it a group leader: the group is the browser too.
        os.killpg(pid, 9)
        # Killed, it could not sign gcloud out of the client's admin account: do that here (lesson 173).
        import gcloud_signout
        left = gcloud_signout.throwaways()

        def _sign_out() -> None:
            time.sleep(2)
            if not gcloud_signout.busy():      # another tenant's setup may own one of them
                for config in left:
                    gcloud_signout.gcloud_browser_auth.cleanup(config)
        threading.Thread(target=_sign_out, daemon=True).start()
        out = core._full_setup_state_path(body.side, aid)
        try:
            with open(out, encoding="utf-8") as fh:
                domain = json.load(fh).get("domain")
        except (OSError, ValueError):
            domain = None
        with open(out, "w", encoding="utf-8") as fh:
            json.dump({"side": body.side, "ok": False, "phases": [], "interrupted": True,
                       "domain": domain, "error": "stopped by you -- start it again"}, fh)
        return True, f"SIGKILL -> group {pid}"
    return await core._gated(op, "full_setup.stop", body, body.side, _stop)


@app.post("/api/v2/full-setup/notice")
async def full_setup_notice(body: core.FullSetupNotice, op: core.Operator = core.Depends(core.operator)):
    """Audited, account/run-specific approval, never a saved blanket acceptance."""
    core.require_admin(op)
    aid = core._resolve_account(body, op)

    def _respond() -> tuple[bool, str]:
        if core._full_setup_pid(body.side, aid) is None:
            return False, f"no {body.side} setup is running"
        import setup_notices
        try:
            setup_notices.write_decision(
                core._full_setup_state_path(body.side, aid) + ".progress",
                body.request_id, body.notice_hash, body.decision)
        except (OSError, ValueError, KeyError) as exc:
            return False, str(exc)
        return True, "Notice response recorded for this setup only; Google must still confirm the next step."
    return await core._gated(op, "full_setup.notice", body, body.side, _respond)


@app.post("/api/v2/full-setup/code")
async def full_setup_code(body: core.FullSetupCode, op: core.Operator = core.Depends(core.operator)):
    """The code Google showed the operator after they signed in on their own device,
    for the setup's gcloud waiting on it (gcloud_browser_auth._await_device)."""
    core.require_admin(op)
    aid = core._resolve_account(body, op)

    def _hand() -> tuple[bool, str]:
        if core._full_setup_pid(body.side, aid) is None:
            return False, f"no {body.side} setup is running"
        path = core._full_setup_state_path(body.side, aid) + ".progress.code"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body.code.strip())
        return True, f"code handed to the {body.side} setup"
    return await core._gated(op, "full_setup.code", body, body.side, _hand)


@app.get("/api/v2/full-setup/status")
async def full_setup_status(side: str, account: int | None = None,
                            op: core.Operator = core.Depends(core.operator)):
    # require_admin, not require_login: these keep the documented
    # X-Operator path working for an SSH-tunnel operator with no
    # SaaS account, while still refusing a caller presenting nothing
    # at all -- which is how the OAuth client id and this tenant's
    # granted scopes were readable from the public internet.
    """Progress of a one-call tenant setup (project, APIs, key, delegation) for one side, and any Google prompt waiting on a person."""
    core.require_reader(op)
    if side not in ("source", "target"):
        raise core.HTTPException(400, "side must be source or target")
    # A superadmin can start a setup on another account's tenant, so they
    # have to be able to watch it. Without this the launch succeeds and the
    # status endpoint reports on the caller's own empty account forever.
    watching = op.account_id if account is None else account
    if account is not None:
        core._require_account_access(account, op)

    def _read() -> dict:
        pid = core._full_setup_pid(side, watching)
        running = pid is not None
        out = core._full_setup_state_path(side, watching)
        partial = out + ".partial"
        result = None
        # When it was written, so a stale failure cannot read as a current
        # one. A TimeoutExpired from a run that died the previous evening
        # sat under "Last setup run: failed" with nothing to date it, on a
        # page beside a healthy tenant -- and the timeout it named had
        # already been removed from the code by then.
        result_at = None
        launched_for = None
        for path in (partial, out):
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                if path == out and isinstance(data, dict):
                    launched_for = data.get("domain")
                if isinstance(data, dict) and "phases" in data:
                    result = data
                    result_at = os.path.getmtime(path)
            except (OSError, ValueError):
                continue
        # Which domain the result belongs to: the card shows it only beside that domain
        # (a September run's "interrupted" sat under a new pair set up in October).
        if result is not None and not result.get("domain"):
            result = {**result, "domain": launched_for}

        progress_pct = progress_label = challenge = handoff = None
        notices = (result or {}).get("notices", [])
        if running:
            # Only meaningful while something is actually running -- once
            # it isn't, this is the last checkpoint a (possibly crashed)
            # run happened to reach, not the current state of anything.
            try:
                with open(out + ".progress", encoding="utf-8") as fh:
                    prog = json.load(fh)
                progress_pct = prog.get("pct")
                progress_label = prog.get("label")
                # A 2-Step prompt on the sign-in the run is blocked on. The
                # browser is headless, so this is the only place it can be
                # seen -- without it the phase just sits there until it
                # times out and reports "likely 2FA".
                challenge = prog.get("challenge") or None
                # A sign-in moved to the operator's own device: what to open there.
                handoff = prog.get("handoff") or None
                notices = prog.get("notices", [])
            except (OSError, ValueError):
                pass
        # The run's own transcript (its stderr, truncated at each launch), for the Jobs
        # page's log: a percentage and a label were all it ever showed of a setup.
        log_lines: list[str] = []
        if running:
            try:
                with open(os.path.join(os.path.dirname(out), f"full-setup-{side}.err"),
                          encoding="utf-8", errors="replace") as fh:
                    log_lines = [x.rstrip() for x in fh if x.strip()][-200:]
            except OSError:
                pass
        # `{"running": true}` in the state file, specifically -- not merely
        # that the file exists. The launcher writes that marker the moment
        # it starts a child and nothing else ever does, so it means "a run
        # began here and never wrote a result". A file that exists for any
        # other reason, or a tenant that has simply never been set up, is
        # not a crash and must not be reported as one. (Caught by
        # test_status_reports_not_running_with_no_result_by_default, which
        # is exactly the case the first version of this got wrong.)
        launched_and_gone = False
        if not running and result is None:
            try:
                with open(out, encoding="utf-8") as fh:
                    launched_and_gone = json.load(fh).get("running") is True
            except (OSError, ValueError):
                launched_and_gone = False
        if launched_and_gone:
            # Started, gone, and left nothing behind. The child writes its
            # result as JSON on stdout (-> .partial); a traceback goes to
            # stderr instead, so a crash leaves an empty .partial and a
            # state file still reading {"running": true}. `running` is a ps
            # scan so it correctly says no -- and the run then simply
            # vanished from the UI with no failure and no reason, while the
            # traceback sat unread in the .err beside it.
            #
            # Live: a `huge` seed passed full_setup's 2-hour subprocess
            # timeout while still working, subprocess killed it, and the
            # TimeoutExpired escaped run_full_setup. The operator saw a card
            # at 99% and then nothing at all.
            err = os.path.join(os.path.dirname(out), f"full-setup-{side}.err")
            why = ""
            try:
                with open(err, encoding="utf-8", errors="replace") as fh:
                    lines = [x.rstrip() for x in fh if x.strip()]
                # The exception line is the useful one; the frames above it
                # are this file's own plumbing.
                # An exception line, or nothing. The last line of a log is
                # not a reason -- for a run that was killed cleanly it is
                # just the last thing it happened to print.
                why = next((x for x in reversed(lines)
                            if "Error" in x or "Exception" in x
                            or "Timeout" in x), "")
            except OSError:
                pass
            # Only when the reason can actually be shown. A state file
            # saying {"running": true} survives forever after a crash, so
            # synthesising on that alone would report the same days-old
            # failure on every later call -- and would invent one for a
            # launch that left no trace at all. An exception line in the
            # .err is the evidence that something died AND the thing worth
            # telling the operator; without it there is nothing useful to
            # say and the honest answer stays "no result".
            if why:
                result = {"ok": False, "crashed": True, "phases": [{
                    "name": f"setup ({side})", "status": "failed",
                    "detail": why[:300],
                }]}
        # Older versions waited at a billing notice and eventually reported a
        # generic timeout/interruption. Keep the interruption, but explain the
        # observed blocker without rerunning sign-in or changing saved state.
        if not running and result and not result.get("ok") and not result.get("actionRequired"):
            try:
                from dwd_helper import recorded_console_blocker
                err_path = os.path.join(os.path.dirname(out), f"full-setup-{side}.err")
                with open(err_path, encoding="utf-8", errors="replace") as fh:
                    fh.seek(0, os.SEEK_END)
                    fh.seek(max(0, fh.tell() - 100_000))
                    previous_lines = fh.read().splitlines()
                blocked = recorded_console_blocker(previous_lines)
                if blocked:
                    result = {**result, "actionRequired": blocked}
            except (OSError, ValueError):
                pass
        return {"running": running, "pid": pid, "result": result,
                "progressPct": progress_pct, "progressLabel": progress_label,
                "challenge": challenge, "handoff": handoff,
                "resultAt": result_at, "lines": log_lines, "notices": notices}
    return await core._off_loop(_read)


@app.get("/api/v2/source-guard")
async def source_guard_view(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """The source's baseline and the latest comparison and audit-log reading."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)
    import source_guard
    from db import MigrationDB

    def _read() -> dict:
        path = core._account_db_path(aid)
        if not path or not os.path.isfile(path):
            return {"snapshotTakenAt": None, "snapshotUsers": 0, "latest": None}
        d = MigrationDB(path)
        try:
            return source_guard.latest(d)
        finally:
            d.close()
    return await core._off_loop(_read)


@app.post("/api/v2/source-guard")
async def source_guard_run(body: core.SourceGuardAction, op: core.Operator = core.Depends(core.operator)):
    """Check now, or (re)take the baseline -- both read the source only, in the background."""
    aid = core._resolve_account(body, op)

    def _go() -> tuple[bool, str]:
        def work():
            try:
                if body.action == "check":
                    core._source_guard_one(aid, force=True)
                else:
                    core._source_guard_baseline(aid)
            except Exception as exc:      # noqa: BLE001
                core.log.warning("source guard %s failed for account %s: %r", body.action, aid, exc)
        threading.Thread(target=work, daemon=True, name=f"source-guard-{aid}").start()
        return True, ("checking the source now; the result appears here in a few minutes"
                      if body.action == "check" else
                      "counting the source now -- the new baseline replaces the old one")
    return await core._gated(op, f"source_guard.{body.action}", body, f"account:{aid}", _go)


@app.get("/api/v2/teardown/known")
async def teardown_known(op: core.Operator = core.Depends(core.operator)):
    """What is actually on file to tear down.

    teardown_start needs a project id or a DWD client id and can discover
    neither -- they live inside the service-account key, not in
    tenant_configs. So the page asked an operator to type identifiers that
    nothing in the UI ever showed them, which in practice means SSH-ing in
    to cat a JSON file.

    Superadmins see every account because the tenants worth tearing down
    are usually somebody else's abandoned trial; everyone else sees their
    own two rows.
    """
    core.require_reader(op)
    accounts = (accounts_auth.list_accounts() if op.is_superadmin
                else [{"id": op.account_id, "email": "", "name": ""}])
    out = []
    for acct in accounts:
        aid = acct.get("id")
        if aid is None:
            continue
        for side in ("source", "target"):
            try:
                cfg = accounts_auth.get_tenant_config(aid, side) or {}
            except (ValueError, sqlite3.Error):
                continue
            key_path = cfg.get("sa_key_path") or ""
            row = {"accountId": aid, "accountEmail": acct.get("email", ""), "accountName": accounts_auth.client_name(acct),
                   "side": side, "domain": cfg.get("domain") or "",
                   "adminEmail": cfg.get("admin_email") or "",
                   "keyPath": key_path, "projectId": "", "clientId": "",
                   "keyPresent": False}
            # The two identifiers teardown actually needs are fields of the
            # key itself. Read only those; never return the private key.
            if key_path and os.path.isfile(key_path):
                row["keyPresent"] = True
                try:
                    with open(key_path, encoding="utf-8") as fh:
                        key = json.load(fh)
                    row["projectId"] = key.get("project_id", "")
                    row["clientId"] = key.get("client_id", "")
                except (OSError, ValueError) as exc:
                    core.log.warning("unreadable key %s: %r", key_path, exc)
            if row["domain"] or row["keyPresent"]:
                out.append(row)
    return {"tenants": out}


@app.post("/api/v2/teardown/start")
async def teardown_start(body: core.StartTeardown, op: core.Operator = core.Depends(core.operator)):
    """Runs teardown_tenant.py detached -- same shape as full_setup_start,
    reversed. Only works where this process runs (needs a real browser and
    Xvfb), same caveat as full-setup."""
    if not body.project and not body.client_id:
        raise core.HTTPException(400, "need project, client_id, or both")
    in_use = await core._off_loop(core._key_in_use, body.project, body.client_id)
    if in_use:
        # The project delete is soft, but the delegation revoke is not -- and the
        # On file table fills this form with LIVE tenants' keys at one click.
        raise core.HTTPException(409, f"refusing: {in_use}. Remove that setup first "
                                 "(Identities -> Delete this setup); this page is for "
                                 "throwaway projects only")

    def _launch() -> tuple[bool, str]:
        admitted, admit_msg = job_admission.try_admit(op.account_id, "teardown")
        if not admitted:
            return False, admit_msg
        out = core._teardown_state_path(op.account_id)
        partial = out + ".partial"
        progress = out + ".progress"
        argv = [core.PY, "teardown_tenant.py", "--admin", body.admin_email,
                "--progress-file", progress, "--json"]
        if body.project:
            argv += ["--project", body.project]
        if body.client_id:
            argv += ["--client-id", body.client_id]

        env = dict(os.environ)
        env["DWD_PASSWORD"] = body.admin_password
        with open(out, "w", encoding="utf-8") as fh:
            json.dump({"running": True}, fh)
        try:
            os.remove(progress)
        except OSError:
            pass
        with open(partial, "wb") as o, \
             open(os.path.join(os.path.dirname(out), "teardown.err"), "wb") as e:
            proc = subprocess.Popen(argv, cwd=core.HERE, stdout=o, stderr=e,
                                    stdin=subprocess.DEVNULL, env=env,
                                    start_new_session=True)
        job_admission.record_pid(op.account_id, "teardown", proc.pid)      # no pid: reaped after 2 minutes (lesson 172)

        def _wait_then_release() -> None:
            proc.wait()
            job_admission.release(op.account_id, "teardown")
        threading.Thread(target=_wait_then_release, daemon=True).start()
        return True, f"teardown started pid {proc.pid}"

    return await core._gated(op, "teardown.start", body,
                        f"project={body.project} client_id={body.client_id}",
                        _launch, extra_check=core.require_superadmin)


def _teardown_running() -> bool:
    return any("teardown_tenant.py" in ln for ln in subprocess.run(
        ["ps", "-eo", "args="], capture_output=True, text=True).stdout.splitlines())


@app.post("/api/v2/teardown/notice")
async def teardown_notice(body: core.TeardownNotice, op: core.Operator = core.Depends(core.operator)):
    """The running teardown's Google notice, approved or declined once (lesson 84)."""
    def _respond() -> tuple[bool, str]:
        if not _teardown_running():
            return False, "no teardown is running"
        import setup_notices
        try:
            setup_notices.write_decision(core._teardown_state_path(op.account_id) + ".progress",
                                         body.request_id, body.notice_hash, body.decision)
        except (OSError, ValueError, KeyError) as exc:
            return False, str(exc)
        return True, "Notice response recorded for this teardown only; Google must still confirm the next step."
    return await core._gated(op, "teardown.notice", body, body.decision, _respond,
                             extra_check=core.require_superadmin)


@app.post("/api/v2/teardown/code")
async def teardown_code(body: core.TeardownCode, op: core.Operator = core.Depends(core.operator)):
    """The code Google showed after the operator finished the teardown's sign-in on their device."""
    def _hand() -> tuple[bool, str]:
        if not _teardown_running():
            return False, "no teardown is running"
        path = core._teardown_state_path(op.account_id) + ".progress.code"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body.code.strip())
        return True, "code handed to the teardown"
    return await core._gated(op, "teardown.code", body, "code", _hand, extra_check=core.require_superadmin)


@app.get("/api/v2/teardown/status")
async def teardown_status(op: core.Operator = core.Depends(core.operator)):
    # require_admin, not require_login: these keep the documented
    # X-Operator path working for an SSH-tunnel operator with no
    # SaaS account, while still refusing a caller presenting nothing
    # at all -- which is how the OAuth client id and this tenant's
    # granted scopes were readable from the public internet.
    """Progress and result of a tenant teardown (Cloud project deleted, delegation revoked)."""
    core.require_reader(op)
    def _read() -> dict:
        running = any("teardown_tenant.py" in ln and "grep" not in ln
                      for ln in subprocess.run(
                          ["ps", "-eo", "args="], capture_output=True,
                          text=True).stdout.splitlines())
        out = core._teardown_state_path(op.account_id)
        partial = out + ".partial"
        result = None
        for path in (partial, out):
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict) and "phases" in data:
                    result = data
            except (OSError, ValueError):
                continue

        progress_pct = progress_label = challenge = handoff = None
        if running:
            try:
                with open(out + ".progress", encoding="utf-8") as fh:
                    prog = json.load(fh)
                progress_pct = prog.get("pct")
                progress_label = prog.get("label")
                # A 2-Step prompt on the sign-in the run is blocked on. The
                # browser is headless, so this is the only place it can be
                # seen -- without it the phase just sits there until it
                # times out and reports "likely 2FA".
                challenge = prog.get("challenge") or None
                handoff = prog.get("handoff") or None
            except (OSError, ValueError):
                pass
        return {"running": running, "result": result,
                "progressPct": progress_pct, "progressLabel": progress_label,
                "challenge": challenge, "handoff": handoff}
    return await core._off_loop(_read)


@app.post("/api/v2/setup/credentials")
async def upload_credentials(body: core.UploadCredentials, op: core.Operator = core.Depends(core.operator)):
    """Upload a service-account key for this account's tenant; refused unless it is a service-account key with every field."""
    core.require_login(op)
    key = body.service_account_key
    if key.get("type") != "service_account":
        raise core.HTTPException(400, "that file's \"type\" is not \"service_account\" -- "
                                 "make sure you uploaded the key provision_gcp.py "
                                 "produced, not some other JSON file")
    missing = [f for f in core._SA_KEY_REQUIRED_FIELDS if not key.get(f)]
    if missing:
        raise core.HTTPException(400, f"key is missing field(s): {', '.join(missing)}")

    def _save() -> tuple[bool, str]:
        key_dir = os.path.join(core.HERE, "keys", str(op.account_id))
        os.makedirs(key_dir, exist_ok=True)
        key_path = os.path.join(key_dir, f"{body.side}-sa.json")
        with open(key_path, "w", encoding="utf-8") as fh:
            json.dump(key, fh)
        os.chmod(key_path, 0o600)
        accounts_auth.update_tenant_config(
            op.account_id, body.side, domain=body.domain, sa_key_path=key_path)
        return True, key["client_id"]
    return await core._gated(op, "setup.upload_credentials", body,
                        f"{body.side}:{body.domain}", _save)
