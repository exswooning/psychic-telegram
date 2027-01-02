"""Write endpoints: starting, stopping and steering jobs (moved out of api_server.py by concern, 16 Dec 2026).

Handlers only: their helpers, request models and state stay in api_server and every one of its names is reached through `core`, so a test
that monkeypatches api_server still reaches them. Imported by api_server where this section was."""
from __future__ import annotations

import accounts_auth
import asyncio
import control_plane_db as cpdb
import json
import os
import scheduled_runs
import sqlite3

import api_server as core

app = core.app


@app.post("/api/v2/migrate/start")
async def migrate_start(body: core.StartMigration, op: core.Operator = core.Depends(core.operator)):
    # The migration being looked at, not the operator's own account -- the
    # same fix the delta endpoint needed, and for the same reason: a
    # superadmin pressing this on somebody else's page would otherwise
    # migrate into an empty account of their own and report success.
    """Start a migration run for this account (Drive, mail and the rest) with its modes, and the follow-ons it will launch."""
    account_id = core._resolve_account(body, op)
    body.mail_mode = core._adminless_mail_mode(account_id, body.mail_mode)

    # Resolved once and written back, so the audit row and the DMS follow-on below both see
    # what this run actually does rather than "not said".
    body.mail_mode = body.mail_mode or core._default_mail_mode(body)
    # server_side is the default (operator, 2026-11-01): no bytes cross this host, so a slow or
    # unreliable line can't bound a run. The benchmark's winner still sets the MAIL mode above;
    # an operator who names a transfer mode keeps it.
    if not body.transfer_mode:
        body.transfer_mode = "server_side"
    if body.sample is not None and body.mail_mode != "engine":
        # Split leaves the rest of the mail to the DMS and dms takes all of it, so
        # either way the mail could not be compared one to one -- the reason to
        # take a sample at all.
        raise core.HTTPException(400, "a sample moves its mail through this tool; "
                                 f"mail_mode {body.mail_mode!r} would leave it to the DMS")
    from config import Settings
    if not body.dry_run:
        # Never refuses on a number it could not read -- only on a known 0 or a known shortfall.
        import tenant_capacity
        try:
            st = Settings(account_id=account_id)
            tgt, src = await asyncio.gather(core._off_loop(tenant_capacity.read, st, "target"),
                                            core._off_loop(tenant_capacity.read, st, "source"))
            why = tenant_capacity.refusal(tgt, src, whole_tenant=not body.users and not body.sample)
        except Exception:      # noqa: BLE001 - advisory
            why = None
        if why:
            raise core.HTTPException(409, f"Not started: {why}.")
        # The host and the pair, asked before anything starts (start_checks.py): disk, route to Google, an
        # upgrade in flight, the DMS login, readiness of both tenants. A failure is named, nothing launches.
        import start_checks as preflight
        try:
            st = Settings(account_id=account_id)
            rows = await core._off_loop(lambda: preflight.check(
                st, needs_dms=body.mail_mode in ("split", "dms") and body.dms_after and not body.users
                and body.sample is None))
            why = preflight.refusal(rows)
        except Exception as exc:      # noqa: BLE001 - a broken check never costs a start
            core.log.warning("preflight could not run: %s", exc)
            why = None
        if why:
            raise core.HTTPException(409, f"Not started: {why}.")
    services, env, ordered = core._mail_plan(body.services, body.mail_mode,
                                        Settings(account_id=account_id).rewrite_drive_links)
    if body.sample is not None:
        env = {**(env or os.environ), "SAMPLE_LIMIT": str(body.sample)}
        ordered = True      # Drive first, so links in the sampled mail can resolve
    if body.transfer_mode == "move" and (body.confirm_move or "").strip().upper() != "MOVE":
        raise core.HTTPException(400, "a move takes every Drive file out of the source -- "
                                 "type MOVE to confirm")
    if body.transfer_mode == "adaptive":
        selected=Settings(account_id=account_id)
        from transfer_policy import SANDBOX
        if (selected.source_domain.lower(),selected.target_domain.lower()) != SANDBOX:
            raise core.HTTPException(400,"Adaptive transfer is currently limited to the s. to t. sandbox")
    if body.transfer_mode:
        env = {**(env or os.environ), "TRANSFER_MODE": body.transfer_mode}
    if body.redo_links:
        env = {**(env or os.environ), "REDO_UNREWRITTEN_LINKS": "true", "REWRITE_DRIVE_LINKS": "true"}
    if body.mail_link_scan and body.mail_mode == "split":
        env = {**(env or os.environ), "MAIL_LINK_SCAN": body.mail_link_scan}
    env = core._tuning_env(body, env)
    if body.record_phases or "RUN_RECORD_SCOPED" in (env or os.environ):
        env = {**(env or os.environ), "RUN_RECORD_SCOPED": "true" if body.record_phases else "false"}
    left_off: list[str] = []
    if not body.dry_run:
        left_off += await core._off_loop(core._apis_for_the_run, account_id)
    if body.full_fidelity and not body.dry_run:
        import fidelity
        try:
            st = Settings(account_id=account_id)
            import scope_guard
            extra, left_off_p = await core._off_loop(
                fidelity.plan, st, fidelity.probe_for(st),
                lambda tenant: scope_guard.can_repair(st, tenant))
            left_off += left_off_p
        except Exception as exc:      # noqa: BLE001 - never blocks the launch itself
            extra = {}
            left_off += [f"full fidelity not checked ({exc}); optional passes stay off"]
        if extra:
            env = {**(env or os.environ), **extra}
    argv = [core.PY, "main.py"] + core._account_argv(account_id)
    if body.dry_run:
        argv.append("--dry-run")
    argv += ["migrate", "--services", ",".join(services)]
    if ordered:
        argv.append("--ordered")
    if body.sample is not None:
        # The run checks itself when it ends, on the server, with nobody watching.
        argv.append("--verify-after")
    for u in body.users:
        argv += ["--user", u]
    target = ",".join(body.users) if body.users else "ALL"
    # env only when there is one (split): every other mode calls exactly as it
    # always did.
    # The DMS: after a clean split run (the mail it owes is only correct once the engine has
    # moved the link mail), beside a dms run (it moves all the mail, nothing waits on it). Only
    # for a whole-tenant, real run -- a sample or a few users leave most mail unmoved either way.
    dms = body.dms_after and not body.dry_run and not body.users and body.sample is None
    # Account-wide repair belongs to runs without a user filter. Selected-user runs
    # can still tally those users, with no autofix. When DMS follows, it tallies once
    # Google's import finishes so the tally does not read the mail as short.
    dms_follows = dms and body.mail_mode == "split"
    then = (["repair"] if not body.dry_run and not body.users else []) + (["dms"] if dms_follows else [])
    if not body.dry_run and not dms_follows and body.sample is None:
        # Without an administrator no import follows to end in a full check and its verdict: a run of everything does itself.
        whole = set(core.VERIFY_AFTER_DMS_SERVICES.split(",")) - {"directory"} <= set(core._expand_all(body.services))
        then.append(core._tally_follow("tally-check" if whole and core._adminless(account_id) else "tally", body.users or None))
    beside = dms and body.mail_mode == "dms"

    def launch() -> tuple[bool, str]:
        kw = {"env": env} if env else {}
        ok, detail = core._run_admitted(argv, account_id, "migrate", **kw, **({"then": then} if then else {}))
        if ok and beside:
            d_ok, d_detail = core._start_dms(account_id, require_clean=False,
                                        why="started automatically alongside a mail_mode=dms migration")
            detail += f"; DMS {'started' if d_ok else 'not started'}: {d_detail}"
        if ok and left_off:
            detail += "; " + "; ".join(left_off)
        return ok, detail
    return await core._gated(op, "migrate.start", body, target, launch)


@app.get("/api/v2/one-to-one")
async def one_to_one_status(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """What the one-to-one verifier last found for each user of this account. It runs on
    its own as each user finishes; see main.migrate_user."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"accountId": None, "users": [], "totals": {}, "onComplete": True, "perService": 25}
    core._require_account_access(aid, op)
    return await core._off_loop(core._verification_view, aid)


@app.get("/api/v2/repair-policy")
async def repair_policy(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """Whether this account's findings are repaired on their own when it is idle
    (verification_repairs; api_server._dispatch_verification_repairs)."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"accountId": None, "enabled": False}
    core._require_account_access(aid, op)
    return {"accountId": aid, "enabled": await core._off_loop(core._repair_policy, aid)}


@app.post("/api/v2/repair-policy")
async def set_repair_policy(body: core.SetRepairPolicy, op: core.Operator = core.Depends(core.operator)):
    """Pause or resume automatic repairs for one account. Pausing stops new repairs from
    being started; one already running finishes its user."""
    aid = core._resolve_account(body, op)

    def go():
        now = core._repair_policy(aid, body.enabled)
        return now == body.enabled, f"automatic repairs {'on' if now else 'paused'}"
    return await core._gated(op, "repair-policy." + ("resume" if body.enabled else "pause"), body,
                        f"account {aid}", go)


@app.get("/api/v2/parity-gate")
async def parity_gate_view(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """The parity gate's verdict for this migration, computed now from the ledger (read-only): PARITY,
    NOT_PARITY or UNVERIFIED, what fails it by kind, what is accepted, what was not migrated and why."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"accountId": None, "verdict": "UNVERIFIED", "users": 0}
    core._require_account_access(aid, op)

    def read():
        import parity_gate
        path = core._ledger_path(aid)
        if not os.path.isfile(path):
            return {"accountId": aid, "verdict": "UNVERIFIED", "users": 0, "usersAtParity": 0,
                    "unverified": [], "differences": [], "accepted": [], "remainder": []}
        with cpdb.ro(path) as conn:
            result = parity_gate.assess(conn, parity_gate._accepted_list(), parity_gate._dms_failed(aid))
        kinds = {}
        for d in result["differences"]:
            k = kinds.setdefault(d["kind"], {"kind": d["kind"], "how": d["how"], "count": 0, "users": set()})
            k["count"] += 1
            k["users"].add(d["user"])
        result["differenceKinds"] = sorted(({**k, "users": sorted(k["users"])} for k in kinds.values()),
                                           key=lambda k: -k["count"])
        result["differences"] = result["differences"][:50]     # the kinds carry the totals
        result.pop("perUser", None)
        return {"accountId": aid, **result}
    return await core._off_loop(read)


@app.post("/api/v2/parity-gate/fine")
async def leave_as_it_is(body: core.LeaveAsItIs, op: core.Operator = core.Depends(core.operator)):
    """Somebody looked at every difference of one kind and says the new account is fine as it is: from now on they count as
    accepted, while they read the same. Changes this migration's own records only, nothing in either Workspace."""
    aid = core._resolve_account(body, op)

    def go():
        import domain_guard
        import parity_gate
        import verification_repairs
        from db import MigrationDB
        path = core._ledger_path(aid)
        if (over := domain_guard.finished(account_id=aid)) or not os.path.isfile(path):
            return False, over or "nothing has been compared yet"
        db = MigrationDB(path)
        try:
            found = [d for d in parity_gate.assess(db.conn, parity_gate._accepted_list())["differences"]
                     if d["kind"] == body.kind and d["how"] == "person"]
            if len(found) != body.items or not all(d.get("fine") for d in found):
                return False, f"This has changed: there are {len(found)} by now. Reload the page and look at them first."
            verification_repairs.leave_as_it_is(db, found)
        finally:
            db.close()
        parity_gate.record(aid, path)
        return True, f"{len(found)} left as they are"
    return await core._gated(op, "parity-gate.fine", body, f"account {aid}: {body.kind}", go)


@app.get("/api/v2/known-issues")
async def known_issues_view(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """Every kind of one-to-one finding: why it happens, how it is fixed, whether that
    fix runs on its own, and how many are open / have been fixed (known_issues.py)."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"accountId": None, "kinds": [], "recent": []}
    core._require_account_access(aid, op)

    def read():
        import known_issues
        path = core._ledger_path(aid)
        if not os.path.isfile(path):
            return {"accountId": aid, "kinds": known_issues.summary_empty(), "recent": []}
        import parity_gate
        with cpdb.ro(path) as conn:
            out = {"accountId": aid, **known_issues.summary(conn)}
        accepted = parity_gate.accepted_kinds((accounts_auth.get_tenant_config(aid, "source") or {}).get("domain") or "")
        for k in out.get("kinds") or []:
            if k.get("id") in accepted:
                k["accepted"] = accepted[k["id"]]       # the operator's word: counted as matching by the gate
        return out
    return await core._off_loop(read)


@app.get("/api/v2/known-issues/{issue_id}/users")
async def known_issue_users(issue_id: str, account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """The users one kind of finding affects in this account: open and fixed counts."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"issue": issue_id, "users": []}
    core._require_account_access(aid, op)

    def read():
        import known_issues
        path = core._ledger_path(aid)
        if not os.path.isfile(path):
            return {"issue": issue_id, "users": []}
        with cpdb.ro(path) as conn:
            return {"issue": issue_id, "users": known_issues.users_for(conn, issue_id)}
    return await core._off_loop(read)


@app.get("/api/v2/migration-checks")
async def migration_checks_view(account_id: int | None = None, offset: int = core.Query(default=0, ge=0),
                                op: core.Operator = core.Depends(core.operator)):
    """The read-only migration checkpoints: reported storage and mailbox coverage, per user."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)
    return await core._off_loop(core._migration_checks_view, aid, offset)


@app.post("/api/v2/one-to-one/run")
async def one_to_one_run(body: core.RunVerification, op: core.Operator = core.Depends(core.operator)):
    """Compare both tenants, then repair supported target differences per finished user.
    Runs as a job of its own (`verify`), including repairs and rechecks, under admission."""
    account_id = core._resolve_account(body, op)
    limit = body.limit
    if limit is None:
        from config import Settings
        limit = Settings(account_id=account_id).verify_sample_per_service
    argv = [core.PY, "verify_sample.py"] + core._account_argv(account_id)
    if limit:
        argv += ["--limit", str(limit)]
    for u in body.users:
        argv += ["--user", u]
    if body.services:
        import verify_sample
        bad = [x for x in body.services if x not in verify_sample.ALL_SERVICES]
        if bad:
            raise core.HTTPException(400, f"unknown service(s) {bad}; known: {list(verify_sample.ALL_SERVICES)}")
        argv += ["--services", ",".join(body.services)]
    target = ",".join(body.users) if body.users else "ALL"
    env = dict(os.environ, VERIFY_WORKERS="auto")
    if body.repair:
        argv += ["--repair-after-user"]
        if "repair" in body.model_fields_set:
            # Asked for by name (the page's "repair what it finds", a campaign's act): repair these users even while
            # automatic repair is paused. The pause stops the dispatcher and follow-ons, not a person's own request --
            # it left every campaign error act "found but not fixed" (VM, 28 Nov 2026).
            argv += ["--repair-requested"]

    def start():
        # A full check reads every mail while the DMS is still writing it: it would report the import as missing mail.
        if limit == 0 and core._dms_importing(account_id):
            return False, ("A full one-to-one check is refused while the DMS is importing this account's mail: it would "
                           "read mail the import has not written yet. Wait for the DMS to finish, or run a sample.")
        return core._run_admitted(argv, account_id, "verify", env=env)
    return await core._gated(op, "one-to-one.run", body, target, start)


@app.get("/api/v2/one-to-one/tenant")
async def one_to_one_tenant(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """The tenant's own one-to-one check, as last run (tenant_verify.py): users, groups,
    shared drives item by item, rooms, and the per-user verdicts. None until it has run."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"report": None}
    core._require_account_access(aid, op)
    import tenant_verify
    return {"report": await core._off_loop(tenant_verify.latest, aid)}


@app.post("/api/v2/one-to-one/tenant/run")
async def one_to_one_tenant_run(body: core.RunTenantVerification, op: core.Operator = core.Depends(core.operator)):
    """Check the whole tenant one to one, now: reads both, writes nothing to either. A job of
    its own (`verify-tenant`), so it shows on the Jobs page with its log."""
    account_id = core._resolve_account(body, op)
    argv = [core.PY, "tenant_verify.py"] + core._account_argv(account_id)
    return await core._gated(op, "one-to-one.tenant", body, "TENANT",
                        lambda: core._run_admitted(argv, account_id, "verify-tenant"))


@app.get("/api/v2/tally")
async def tally_status(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """What the per-user tally last found for each user of this account. It runs on its
    own as each user finishes; see main.migrate_user and tally.tally_user_and_save."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"accountId": None, "users": [], "totals": {}, "onComplete": True}
    core._require_account_access(aid, op)
    return await core._off_loop(core._tally_view, aid)


@app.get("/api/v2/dms/per-user")
async def dms_per_user(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """Each mailbox's message count on the target against the source, for a bar per user while the DMS
    imports. Read-only on both tenants; counted at most once a minute (dms_progress.FRESH_SEC)."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"at": None, "users": []}
    core._require_account_access(aid, op)

    def _read() -> dict:
        import dms_progress
        from auth import AuthManager
        from config import Settings
        from db import MigrationDB

        def pairs():
            db = MigrationDB(Settings(account_id=aid).db_path)
            try:
                from db import mail_account
                return [(r["source_email"], mail_account(db, r["source_email"], r["target_email"]), r["status"])
                        for r in db.all_identities()
                        if r["entity_type"] == "user" and r["target_email"]]
            finally:
                db.close()
        return dms_progress.view(aid, lambda: AuthManager(Settings(account_id=aid)), pairs)
    return await core._off_loop(_read)


@app.post("/api/v2/dms/start")
async def dms_start(body: core.DmsStart, op: core.Operator = core.Depends(core.operator)):
    """Run the DMS pipeline again for this migration -- the same job the automatic follow-on starts
    (dms_pipeline: decide who is ready, import as a delta on the existing map, reconcile, align labels),
    followed by the verify with repair and the parity gate. For a cutover's final mail and for a run whose
    DMS was stopped. Refused while one is already running (job admission)."""
    account_id = core._resolve_account(body, op)
    import oversight
    for side in ("target", "source"):      # the import reads the source and writes the target
        why = oversight.tenant_not_ready(account_id, side)
        if why:
            raise core.HTTPException(409, why)
    return await core._gated(op, "dms.start", body, f"account:{account_id}",
                        lambda: core._start_dms(account_id, require_clean=False, fresh=body.fresh_import,
                                           check_only=body.check_only, link_mail_later=body.link_mail_later,
                                           only_users=[u.strip() for u in body.only_users if u.strip()],
                                           why=f"started by {op.name}: {body.reason}"))


@app.post("/api/v2/tally/run")
async def tally_run(body: core.RunVerification, op: core.Operator = core.Depends(core.operator)):
    """Count both tenants for the chosen users (or every user). Use `repair=False`
    to count without scheduling autofix. Runs as a job named `user-tally` so it
    never shares a slot or a log file with the whole-tenant `main.py tally` behind "Run
    tally" on the reports panel; the two can run independently and neither's output lands
    in the other's log. `limit` from RunVerification is unused here (a tally is exhaustive,
    not sampled) and accepted only so the two share one request shape."""
    account_id = core._resolve_account(body, op)
    users = [u.strip() for u in body.users]
    if any(not u or "," in u for u in users):
        raise core.HTTPException(400, "each selected user must be a single non-blank address")
    argv = [core.PY, "tally.py"] + core._account_argv(account_id)
    for u in users:
        argv += ["--user", u]
    target = ",".join(users) if users else "ALL"
    then = core._tally_follow("tally_fix", users) if body.repair else None
    return await core._gated(op, "tally.run", body, target,
                        lambda: core._run_admitted(argv, account_id, "user-tally", then=then))


@app.post("/api/v2/copy-safety/start")
async def copy_safety_start(body: core.CopySafetyStart, op: core.Operator = core.Depends(core.operator)):
    """Does a server-side copy by this source user change anything on the source? An admitted
    job named `copy-safety`; it refuses a government source itself, and again here."""
    account_id = core._resolve_account(body, op)

    def _start() -> tuple[bool, str]:
        import copy_safety
        from config import Settings
        why = copy_safety.refuse_reason(Settings(account_id=account_id), body.user)
        if why:
            return False, why
        argv = [core.PY, "copy_safety.py", "--account", str(account_id), "--user", body.user,
                "--per-type", str(body.per_type), "--settle-min", str(body.settle_min), "--apply"]
        return core._run_admitted(argv, account_id, "copy-safety")
    return await core._gated(op, "copy_safety.start", body, body.user, _start)


@app.get("/api/v2/copy-safety/latest")
async def copy_safety_latest(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """The newest copy-safety report of this account, or null."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)

    def _read():
        import glob
        import json as _json
        found = sorted(glob.glob(os.path.join(core.HERE, "logs", str(aid), "copy-safety-*.json")))
        if not found:
            return None
        with open(found[-1]) as fh:
            return {**_json.load(fh), "file": os.path.basename(found[-1])}
    return await core._off_loop(_read)


@app.post("/api/v2/move-probe/run")
async def move_probe_run(body: core.MoveProbeStart, op: core.Operator = core.Depends(core.operator)):
    """Try moving a one-byte file between the two tenants through a shared drive, by each route a
    move could use (move_probe.py). An admitted job named `move-probe`; it writes to the source
    only when that is a declared sandbox, and says so when it is not."""
    account_id = core._resolve_account(body, op)
    argv = [core.PY, "move_probe.py"] + core._account_argv(account_id)
    return await core._gated(op, "move_probe.run", body, "move-probe",
                        lambda: core._run_admitted(argv, account_id, "move-probe"))


@app.get("/api/v2/move-probe")
async def move_probe_latest(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """What the last probe of THIS pair found, per route, and whether a move run may be offered:
    only a direct pass, the one route the engine moves by."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)

    def _read():
        import move_probe
        from config import Settings
        from db import MigrationDB
        st = Settings(account_id=aid)
        path = core._ledger_path(aid)
        results = move_probe.latest(MigrationDB(path), st) if os.path.isfile(path) else []
        by = {r["route"]: r for r in results}
        return {"accountId": aid, "pair": move_probe.pair_key(st), "results": results,
                "moveAvailable": bool((by.get("direct") or {}).get("ok")),
                "otherRouteOnly": bool((by.get("source-drive") or {}).get("ok")
                                       and not (by.get("direct") or {}).get("ok"))}
    return await core._off_loop(_read)


@app.get("/api/v2/mirror")
async def mirror_status(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """The pair's mirror: its settings, last cycles, lag, held deletions and conflicts."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"accountId": None}
    core._require_account_access(aid, op)
    return await core._off_loop(core._mirror_view, aid)


@app.get("/api/v2/mirror/migrations")
async def mirror_migrations(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """The migrations a mirror can follow: this account's launches that started,
    newest first, each with the users it chose (none = the whole tenant)."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)

    def _read() -> list[dict]:
        with cpdb.ro() as conn:
            rows = conn.execute(
                "SELECT id, started_at, reason, params_json FROM operator_actions_log "
                "WHERE action='migrate.start' AND outcome='OK' AND account_id IS ? "
                "ORDER BY started_at DESC LIMIT 30", (aid,)).fetchall()
        out = []
        for r in rows:
            try:
                p = json.loads(r["params_json"] or "{}")
            except ValueError:
                p = {}
            if p.get("dry_run"):
                continue
            out.append({"id": r["id"], "startedAt": r["started_at"], "reason": r["reason"],
                        "users": p.get("users") or []})
        return out
    return {"accountId": aid, "migrations": await core._off_loop(_read)}


@app.put("/api/v2/mirror/settings")
async def mirror_settings(body: core.MirrorSettingsBody, op: core.Operator = core.Depends(core.operator)):
    """On/off, interval (at least 5 minutes), deletion mode and cap."""
    import mirror_scheduler as ms
    account_id = core._resolve_account(body, op)

    def go() -> tuple[bool, str]:
        if body.enabled and core._adminless(account_id):
            return False, ms.NEEDS_ADMIN
        try:
            import background_delta as bg
            prior = bg.config(account_id)
            background = body.background if body.background is not None else prior.get('background', False)
            follow = body.follow_domains if body.follow_domains is not None else prior.get('follow_domains', False)
            recovery = {"source": body.source_recovery_admins if body.source_recovery_admins is not None else prior.get('recovery_admins', {}).get('source', []),
                        "target": body.target_recovery_admins if body.target_recovery_admins is not None else prior.get('recovery_admins', {}).get('target', [])}
            for candidates in recovery.values():
                if any(e.count('@') != 1 or not all(e.split('@')) or any(ch.isspace() for ch in e) for e in candidates):
                    raise ValueError("Recovery administrators must be complete email addresses")
            if follow and not background:
                raise ValueError("Domain follow-up requires background mode")
            if follow:
                from config import Settings
                import tenant_follow
                tenant_follow.arm(Settings(account_id=account_id), body.users, recovery)
            with cpdb.rw() as c:
                c.execute("INSERT INTO background_deltas(account_id,background,follow_domains,recovery_admins,state,updated_at) VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(account_id) DO UPDATE SET background=excluded.background,follow_domains=excluded.follow_domains,recovery_admins=excluded.recovery_admins,state=excluded.state,quiet_since=NULL,completed_at=NULL,updated_at=excluded.updated_at",
                    (account_id, int(background), int(follow), json.dumps(recovery),
                     'FOLLOWING' if background and body.enabled else 'OFF', bg.now()))
            saved = ms.save_settings(account_id, enabled=body.enabled, interval_min=body.interval_min,
                                     deletion_mode=body.deletion_mode, cap_pct=body.cap_pct, by=op.name,
                                     users=body.users)
        except (ValueError, OSError) as exc:
            return False, str(exc)
        return True, ("mirror on, every %d min" % saved["interval_min"]) if saved["enabled"] else "mirror off"
    return await core._gated(op, "mirror.settings", body, str(account_id), go)


@app.post("/api/v2/mirror/run")
async def mirror_run(body: core.MirrorAccount, op: core.Operator = core.Depends(core.operator)):
    """One cycle now, as the job "mirror" -- queued behind other jobs like any other."""
    account_id = core._resolve_account(body, op)
    return await core._gated(op, "mirror.run", body, str(account_id), lambda: core._start_mirror(account_id))


@app.post("/api/v2/mirror/deletions")
async def mirror_deletions(body: core.MirrorDecision, op: core.Operator = core.Depends(core.operator)):
    """A person's answer to deletions a cycle held: apply them (each to the target's bin)
    or keep them. Runs as the job "mirror", so it never lands mid-cycle; the pair's
    deletions resume afterwards either way."""
    account_id = core._resolve_account(body, op)
    return await core._gated(op, f"mirror.deletions.{body.decision}", body, str(account_id),
                        lambda: core._start_mirror(account_id, decide=body.decision))


@app.get("/api/v2/runs/{account_id}/phases")
async def run_phases_view(account_id: int, op: core.Operator = core.Depends(core.operator)):
    """The latest migrate run's record: its phases in order, each PENDING / RUNNING / DONE /
    STOPPED / FAILED with times, and where a start now would resume (`resumeFrom`)."""
    core.require_login(op)
    core._require_account_access(account_id, op)

    def read():
        import run_phases
        path = core._ledger_path(account_id)
        if not os.path.isfile(path):
            return {"accountId": account_id, "record": None}
        try:
            with cpdb.ro(path) as conn:
                left = conn.execute("SELECT COUNT(*) FROM identity_map WHERE entity_type='user' AND status<>'DONE'").fetchone()[0]
                users = conn.execute("SELECT COUNT(*) FROM identity_map WHERE entity_type='user'").fetchone()[0]
                # A failed or stopped record is history once every account has finished in a later pass: the card says so
                # instead of showing red "failed" chips over a finished migration (a. -> b., 13 Dec 2026).
                return {"accountId": account_id, "record": run_phases.latest(conn), "allUsersDone": bool(users) and not left}
        except sqlite3.OperationalError:      # a ledger from before run_phases
            return {"accountId": account_id, "record": None}
    return await core._off_loop(read)


@app.get("/api/v2/history")
async def history(account_id: int | None = None, everyone: bool = False, checks: bool = True, limit: int = 200,
                  fold: bool = False, op: core.Operator = core.Depends(core.operator)):
    """Every run this account has ever had, newest first -- migrate, delta, seed,
    reset, wipe, full-setup, verify, tally, dms, trim-filler, repair -- or, with `everyone`,
    those of every migration this login may open. `checks=false` leaves out the runs that only
    look; `fold=true` shows catch-ups that ended clean one after another as one row, with how many (`times`) and
    `since` when; `limit` at a time, `more` when there are older ones. See _history_view."""
    core.require_login(op)
    limit, skip = max(1, min(limit, 5000)), () if checks else core.CHECK_RUNS
    if everyone:
        return await core._off_loop(core._history_of_everyone, op, limit, skip, fold)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"accountId": None, "runs": [], "more": False}
    core._require_account_access(aid, op)
    return await core._off_loop(core._history_view, aid, limit, skip, fold)


@app.get("/api/v2/quick/latest")
async def quick_latest(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """The newest one-to-one verification a quick migration saved for this account,
    or null. Written by the run itself on the server, so it is here whether or not
    anyone was watching when it finished."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"report": None}
    core._require_account_access(aid, op)
    import verify_sample

    def _this_pair():
        # A previous pair's quick check is not this pair's (it read "seeduser122" under
        # gorkhatweed.com -> s.sarafgloabalexim.com).
        from config import Settings
        rep = verify_sample.latest(aid)
        st = Settings(account_id=aid)
        pair = ((st.source_domain or "").lower(), (st.target_domain or "").lower())
        if rep and all(pair) and ((rep.get("sourceDomain") or "").lower(),
                                  (rep.get("targetDomain") or "").lower()) != pair:
            return None
        return rep
    return {"report": await core._off_loop(_this_pair)}


@app.get("/api/v2/quick/latest.md")
async def quick_latest_markdown(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """The same verification as a document to read or hand to Claude Code."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        raise core.HTTPException(404, "no account in context")
    core._require_account_access(aid, op)
    import verify_sample
    path = os.path.join(verify_sample.quick_dir(aid), "latest.md")
    if not os.path.isfile(path):
        raise core.HTTPException(404, "no quick migration has been verified yet")
    return core.FileResponse(path, media_type="text/markdown", filename=f"quick-verification-{aid}.md",
                        content_disposition_type="attachment")


@app.get("/api/v2/catch-up")
async def catch_up_view(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """This migration's catch-up schedule: every N hours (0.5 = half an hour, 0 = off), the last and next catch-up, and
    why it stopped."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)
    import catch_up
    return {"accountId": aid, **(await core._off_loop(catch_up.state, aid))}


@app.put("/api/v2/catch-up")
async def catch_up_set(body: core.CatchUpSettings, op: core.Operator = core.Depends(core.operator)):
    """Catch up every half hour (0.5) or every N hours (to 168; 0 turns it off): a Delta with split mail, then Google's
    import, until the migration is approved or a domain switch is recorded (catch_up.py)."""
    core.require_admin(op)
    aid = core._resolve_account(body, op)
    import catch_up

    def _set() -> tuple[bool, str]:
        catch_up.set_every(aid, body.every_hours, op.name)
        return True, (f"catch-up {catch_up.words(body.every_hours)} for account {aid}" if body.every_hours
                      else f"catch-up schedule off for account {aid}")
    return await core._gated(op, "catch_up.settings", body, f"account:{aid}", _set)


@app.get("/api/v2/cutover")
async def cutover_view(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """The checklist before and after a domain switch (cutover.py): what to prepare, then the final Delta, mail DNS,
    signatures, apps to sign back into, approval, with a message to send people whose signature only they can set."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)
    import cutover
    return await core._off_loop(cutover.view, aid)


@app.post("/api/v2/cutover/check")
async def cutover_check(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """Read the checklist's DNS, signatures and apps again now (read-only on both Workspaces), then the checklist."""
    core.require_admin(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)
    import cutover
    return await core._off_loop(cutover.check, aid)


@app.post("/api/v2/cutover/addresses")
async def cutover_addresses(body: core.ApproveComplete, op: core.Operator = core.Depends(core.operator)):
    """Give every migrated person and group in the new Workspace their address on the domain that switched, and each
    extra address to whoever had it in the old one (switch_addresses.give). Nothing is deleted; again does what is left."""
    core.require_admin(op)
    aid = core._resolve_account(body, op)
    import switch_addresses
    return await core._gated(op, "cutover.addresses", body, f"account:{aid}", lambda: switch_addresses.give(aid))


@app.post("/api/v2/migrate/schedule")
async def schedule_add(body: core.ScheduleMigration, op: core.Operator = core.Depends(core.operator)):
    """Start a migration at a chosen hour. Stores the body the Start dialog would have sent;
    the loop below sends it through migrate_start when the time comes, so every gate, audit
    row and queue rule applies then, not now."""
    core.require_admin(op)
    account_id = core._resolve_account(body, op)
    try:
        when = scheduled_runs.chosen_time(body.run_at)
    except ValueError as exc:
        raise core.HTTPException(400, str(exc)) from exc
    payload = body.model_dump(exclude={"run_at"})
    payload["account_id"] = account_id
    run_id = await core._off_loop(scheduled_runs.add, account_id, when, payload, op.name)
    return {"id": run_id, "runAt": when}


@app.get("/api/v2/migrate/schedule")
async def schedule_list(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """Migrations and catch-ups set to start at a later time, and what became of the last ones."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)
    return {"runs": await core._off_loop(scheduled_runs.listing, aid)}


@app.delete("/api/v2/migrate/schedule/{run_id}")
async def schedule_cancel(run_id: int, account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """Cancel a scheduled migration start that has not begun."""
    core.require_admin(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)
    if not await core._off_loop(scheduled_runs.cancel, run_id, aid):
        raise core.HTTPException(404, "no pending scheduled run with that id")
    return {"cancelled": run_id}
