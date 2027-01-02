"""Heartbeat: each node self-reports (moved out of api_server.py by concern, 16 Dec 2026).

Handlers only: their helpers, request models and state stay in api_server and every one of its names is reached through `core`, so a test
that monkeypatches api_server still reaches them. Imported by api_server where this section was."""
from __future__ import annotations

import contextlib
import control_plane_db as cpdb
import json
import logging
import os
import subprocess
import threading
import time
from datetime import datetime, timezone

import api_server as core

app = core.app


@app.post("/api/v2/provision/start")
async def provision_start(body: core.StartProvision, op: core.Operator = core.Depends(core.operator)):
    """
    Launch `main.py provision-users` detached, same as benchmark launches --
    it survives the request, and progress is read back from the log rather
    than held in this process's memory, so a restart does not lose it.
    """
    def _launch() -> tuple[bool, str]:
        argv = ([core.PY, "main.py"] + core._account_argv(op.account_id)
                + ["provision-users", "--tenant", body.tenant, "--yes", "--launcher-admitted"])
        if body.dry_run:
            argv.append("--dry-run")
        return core._run_admitted(argv, op.account_id, "provision-users")
    return await core._gated(op, "provision.start", body, body.tenant, _launch)


@app.get("/api/v2/user-profiles")
async def user_profiles_status(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """Directory profiles compared source against target, per user (newest run)."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)
    def read():
        from types import SimpleNamespace
        import user_profiles
        path = core._ledger_path(aid)
        if not os.path.isfile(path):
            return []
        with cpdb.ro(path) as c:
            return user_profiles.latest(SimpleNamespace(conn=c))
    return {"profiles": await core._off_loop(read), "adminless": core._adminless(aid)}


@app.get("/api/v2/user-profiles/export.csv")
async def user_profiles_csv(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """The same profile comparison, as a CSV download."""
    core.require_login(op)
    result = await core.user_profiles_status(account_id, op)
    import user_profiles
    from fastapi.responses import Response
    return Response(user_profiles.export_csv(result["profiles"]), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="user-profile-comparison.csv"'})


@app.post("/api/v2/user-profiles/start")
async def user_profiles_start(body: core.SyncUserProfiles, op: core.Operator = core.Depends(core.operator)):
    """Copy Directory profiles (title, phone, manager and the like) onto the target, or a dry run that only compares."""
    aid = core._resolve_account(body, op)
    argv = [core.PY, "user_profiles.py"] + core._account_argv(aid) + ["--launcher-admitted"]
    if not body.dry_run:
        argv.append("--apply")
    return await core._gated(op, "user-profiles.sync", body, "TARGET_PROFILES",
        lambda: core._run_admitted(argv, aid, "user-profiles"))


@app.get("/api/v2/provision/status")
async def provision_status(tenant: str = "target", op: core.Operator = core.Depends(core.operator)):
    """Running state + live progress, parsed from the log the launch wrote.

    Total is `identity_count()` -- the same denominator provision-users
    itself iterates -- not a guess, so "N of M" always means the same N/M
    the CLI would print.

    identity_count() itself still reads the SHARED control-plane db
    (cpdb.ro()) -- correct for the legacy account, an approximation for a
    real SaaS account until identity_count() also learns to take an
    account_id. Flagged here rather than silently shipped as exact: a
    provisioning progress bar reading the wrong denominator is confusing,
    not dangerous, and this endpoint already has no per-account identity
    table to read from yet.
    """
    core.require_reader(op)
    def _read() -> dict:
        log_path = core._provision_log_path(tenant, op.account_id)
        ps = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True,
                            text=True).stdout
        pid = None
        needle = (f"--account-id {op.account_id}" if op.account_id is not None else None)
        for line in ps.splitlines():
            if ("provision-users" in line and f"--tenant {tenant}" in line
                    and "grep" not in line
                    and (needle is None or needle in line)):
                pid = int(line.strip().split(None, 1)[0])
                break
        if not os.path.isfile(log_path):
            return {"running": pid is not None, "pid": pid, "created": 0,
                    "failed": 0, "total": cpdb.identity_count(op.account_id), "tail": []}
        with open(log_path, encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
        starts = [i for i, line in enumerate(lines) if line.startswith("=== run started ")]
        if starts:
            lines = lines[starts[-1] + 1:]
        parsed = core._parse_provision_log(lines)
        return {"running": pid is not None, "pid": pid,
                "created": parsed["created"], "existing": parsed["existing"],
                "failed": parsed["failed"], "users": parsed["users"],
                "total": cpdb.identity_count(op.account_id),
                # Redacted, not raw: provision.py prints each new account's
                # password once, and this response goes to a browser.
                "tail": [("        password: <hidden>"
                          if core._PROVISION_SECRET_RE.search(ln) else ln.rstrip())
                         for ln in lines[-30:]]}
    return await core._off_loop(_read)


@app.post("/api/v2/identities/auto-map")
async def identities_auto_map(body: core.BuildIdentityMap,
                              op: core.Operator = core.Depends(core.operator)):
    """Build identity_map by matching localparts across the two tenants.

    A UI front end for `main.py init-db --auto-map`, not a second
    implementation -- same reasoning as provision.start above. It runs
    detached and writes to a log the status endpoint reads, because
    listing both directories on a 200-account tenant takes longer than a
    request should hold.
    """
    core.require_login(op)
    # The account on screen, not the caller's own: a superadmin mapping another
    # account's pair mapped its OWN empty account instead.
    aid = core._resolve_account(body, op)

    def _launch() -> tuple[bool, str]:
        log = core._identity_map_log_path(aid)
        argv = ([core.PY, "main.py"] + core._account_argv(aid)
                + ["init-db", "--auto-map"])
        if body.include_missing:
            argv.append("--include-missing")
        with open(log, "wb") as fh:
            proc = subprocess.Popen(argv, cwd=core.HERE, stdout=fh,
                                    stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL,
                                    start_new_session=True)
        threading.Thread(target=core._discover_when_mapped, args=(proc, aid), daemon=True).start()
        return True, f"building the identity map, pid {proc.pid}; the source is indexed when it finishes"

    return await core._gated(op, "identities.auto_map", body, "identity_map", _launch)


@app.post("/api/v2/experiments/{name}/start")
async def experiment_start(name: str, body: core.ExperimentAction, op: core.Operator = core.Depends(core.operator)):
    """Bookmark every log and the ledger now (run_digest.py start), so the digest built later reads
    only what this experiment wrote. Read-only on everything but its own folder."""
    core._experiment_dir(name)
    aid = core._resolve_account(body, op)

    def _launch() -> tuple[bool, str]:
        out = subprocess.run([core.PY, "run_digest.py", "start", "--account", str(aid), "--name", name],
                             cwd=core.HERE, capture_output=True, text=True, timeout=120)
        return out.returncode == 0, (out.stdout or out.stderr).strip()[-300:]
    return await core._gated(op, "experiment.start", body, name, _launch)


@app.post("/api/v2/experiments/{name}/digest")
async def experiment_digest(name: str, body: core.ExperimentAction, op: core.Operator = core.Depends(core.operator)):
    """Fold what the experiment appended into digest.md/json, detached: reading a long run's logs
    takes longer than a request should hold, and it must not take the account's job slot."""
    d = core._experiment_dir(name)
    aid = core._resolve_account(body, op)
    if not os.path.isfile(os.path.join(d, "bookmark.json")):
        raise core.HTTPException(409, "bookmark this experiment first")

    def _launch() -> tuple[bool, str]:
        with open(os.path.join(d, "digest.log"), "wb") as fh:
            proc = subprocess.Popen([core.PY, "run_digest.py", "digest", "--account", str(aid), "--name", name],
                                    cwd=core.HERE, stdout=fh, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, start_new_session=True)
        return True, f"building the digest, pid {proc.pid}"
    return await core._gated(op, "experiment.digest", body, name, _launch)


@app.get("/api/v2/experiments")
async def experiments(account_id: int | None = None, name: str | None = None,
                      op: core.Operator = core.Depends(core.operator)):
    """This account's experiments, and with `name` that one's digest page."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)

    def _read() -> dict:
        root = os.path.join(core.HERE, "logs", "experiments")
        rows = []
        for n in sorted(os.listdir(root)) if os.path.isdir(root) else []:
            try:
                with open(os.path.join(root, n, "bookmark.json"), encoding="utf-8") as fh:
                    mark = json.load(fh)
            except (OSError, ValueError):
                continue
            if mark.get("account") != aid:
                continue
            dj = os.path.join(root, n, "digest.json")
            building = any(f"run_digest.py digest --account {aid} --name {n}" in ln for ln in
                           subprocess.run(["ps", "-eo", "args="], capture_output=True, text=True).stdout.splitlines())
            rows.append({"name": n, "startedAt": mark.get("startedAt"), "building": building,
                         "digestAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(os.path.getmtime(dj)))
                         if os.path.isfile(dj) else None})
        out: dict = {"experiments": rows}
        if name:
            md = os.path.join(core._experiment_dir(name), "digest.md")
            if os.path.isfile(md) and any(r["name"] == name for r in rows):
                with open(md, encoding="utf-8") as fh:
                    out["digest"] = fh.read()
        return out
    return await core._off_loop(_read)


@app.get("/api/v2/identities/status")
async def identities_status(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """How many users are mapped, and how the last build went."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)

    def _read() -> dict:
        log = core._identity_map_log_path(aid)
        running = False
        needle = (f"--account-id {aid}"
                  if aid is not None else None)
        ps = subprocess.run(["ps", "-eo", "args="], capture_output=True,
                            text=True).stdout
        for line in ps.splitlines():
            if ("init-db" in line and "--auto-map" in line
                    and "grep" not in line
                    and (needle is None or needle in line)):
                running = True
                break
        tail: list[str] = []
        at = None
        if os.path.isfile(log):
            at = datetime.fromtimestamp(os.path.getmtime(log), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            with open(log, encoding="utf-8", errors="replace") as fh:
                tail = [ln.rstrip() for ln in fh.readlines()[-25:]]
        return {"running": running,
                "mapped": cpdb.identity_count(aid),
                "at": at,
                "tail": tail}

    return await core._off_loop(_read)


class EditIdentityMap(core.WriteAction):
    """Hand-made changes to one migration's identity map. Each pair names a "source" and any of:
    "target" (where everything goes; "" takes the person out of the map) and "mail" (where their
    mail goes, if not there; "" sends mail with everything else)."""
    account_id: int | None = None
    pairs: list[dict[str, str]] = []


@app.get("/api/v2/identities/map")
async def identities_map(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """Every source -> target pair of one migration, with any mail override, for the User map page; and who is in the old
    Workspace without being in it (target "")."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)

    def read() -> dict:
        path = core._ledger_path(aid)
        if not os.path.isfile(path):
            return {"rows": []}
        from db import MigrationDB
        import switch_addresses
        db = MigrationDB(path)
        mail = db.mail_overrides()
        rows = [dict(r) | {"mail_email": mail.get(r["source_email"])} for r in db.conn.execute(
            "SELECT source_email, target_email, entity_type, CASE entity_type WHEN 'left' THEN 'LEFT OUT' ELSE status END "
            "status FROM identity_map ORDER BY source_email")]
        return {"rows": rows + [{"source_email": a, "target_email": "", "entity_type": "user", "status": "NOT MIGRATED"} for a
                                in switch_addresses.left_out(aid, {r["source_email"]: r["target_email"] for r in rows})]}
    return await core._off_loop(read)


@app.post("/api/v2/identities/map")
async def identities_map_edit(body: EditIdentityMap, op: core.Operator = core.Depends(core.operator)):
    """Save hand-drawn pairs. Refused while a job runs on this migration (a pass reads the map as it
    goes), and for anyone whose items are already migrated: the ledger maps them into the account they
    went to, so the next run would skip them and nothing would reach the new one. Undo or reset first -- except
    for who left because that account was deleted (people_left): those records go, and they start afresh."""
    core.require_login(op)
    aid = core._resolve_account(body, op)

    def _apply() -> tuple[bool, str]:
        import job_admission
        if any(r.get("account_id") == aid for r in job_admission.list_active()):
            return False, "a job is running on this migration; change the map when it is idle"
        path = core._ledger_path(aid)
        if not os.path.isfile(path):
            return False, "this migration has no ledger yet"
        from db import MigrationDB
        db = MigrationDB(path)
        import people_left
        import reset_drive_ledger
        current = {r["source_email"]: r["target_email"] for r in db.all_identities()}
        lost = people_left.lost_account(db)
        mail_now = db.mail_overrides()
        edits, moved = [], []
        for p in body.pairs:
            src = (p.get("source") or "").strip().lower()
            tgt = (p["target"].strip().lower() if "target" in p else current.get(src, ""))
            mail = (p["mail"].strip().lower() if "mail" in p else mail_now.get(src, ""))
            for a in (src, tgt, mail):
                if a and "@" not in a or not src:
                    return False, f"not an address: {a or '(empty)'}"
            if not tgt and mail:
                return False, f"{src}: mail needs the person to be mapped too"
            mail = "" if mail == tgt else mail
            target_moves = tgt != current.get(src, "")
            mail_moves = (mail or tgt) != (mail_now.get(src) or current.get(src, ""))
            n = db.conn.execute("SELECT COUNT(*) FROM id_mapping WHERE source_user=?"
                                + ("" if target_moves else " AND type IN ('message','draft')"), (src,)).fetchone()[0]
            # Whose mail goes to an account of its own still has it there: not this way out.
            if (target_moves or mail_moves) and n and not (target_moves and src in lost and src not in mail_now):
                moved.append(src)
            edits.append((src, tgt, mail))
        if moved:
            return False, (f"already migrated, so a new account would get nothing (the ledger maps their items "
                           f"into the old one); undo or reset them first: {', '.join(moved[:5])}")
        for src, tgt, _ in edits:
            if src in lost and tgt != current[src]:
                reset_drive_ledger.reset_service_ledger(db, src, tuple(reset_drive_ledger.SERVICE_TYPES))
        with db.write() as conn:
            for src, tgt, mail in edits:
                conn.execute("DELETE FROM mail_target_map WHERE source_email=?", (src,))
                if not tgt:
                    conn.execute("DELETE FROM identity_map WHERE source_email=?", (src,))
                    continue
                conn.execute(
                    "INSERT INTO identity_map (source_email, target_email, notes) VALUES (?,?,'mapped by hand') "
                    "ON CONFLICT(source_email) DO UPDATE SET target_email=excluded.target_email, "
                    # Who is left out stays so, with the reason, until they are given another account.
                    "notes=CASE WHEN entity_type='left' AND target_email=excluded.target_email THEN notes ELSE 'mapped by hand' END, "
                    "entity_type=CASE WHEN target_email=excluded.target_email THEN entity_type ELSE 'user' END",
                    (src, tgt))
                if mail:
                    conn.execute("INSERT INTO mail_target_map (source_email, target_email) VALUES (?,?)", (src, mail))
        db._identity_cache = None
        import switch_addresses
        if switch_addresses._load(aid).get("joined"):      # the problem that asked for this closes now, not tomorrow
            with contextlib.suppress(Exception):
                switch_addresses.note(aid)
        return True, f"{len(edits)} change(s) saved to the identity map"

    return await core._gated(op, "identities.map_edit", body, "identity_map", _apply)


@app.get("/api/v2/benchmark/results")
async def benchmark_results(op: core.Operator = core.Depends(core.operator)):
    """Every completed run, newest first, read from benchmarks/*.json."""
    # Operator tooling, same rule as the other status reads.
    core.require_reader(op)
    def _read() -> list[dict]:
        d = os.path.join(core.HERE, "benchmarks")
        if not os.path.isdir(d):
            return []
        out = []
        for name in sorted(os.listdir(d), reverse=True):
            if not name.endswith(".json") or name.endswith("-acl.json"):
                continue
            try:
                with open(os.path.join(d, name), encoding="utf-8") as fh:
                    r = json.load(fh)
                # Re-judge rather than trust the stored verdict.
                #
                # `passed` was written by whatever judge existed when the run
                # finished, and that judge has had real gates added since --
                # a crashed run that migrated 0 files is sitting in this
                # directory recorded as PASS. Replaying the current gates
                # over the stored numbers keeps history comparable instead of
                # leaving a known-false green row to be compared against.
                verdict, stale = r.get("passed"), False
                try:
                    import benchmark_run
                    verdict, _ = benchmark_run.judge(
                        dict(r), set(r.get("deadAccountsExcluded") or []))
                    stale = bool(r.get("passed")) != bool(verdict)
                except Exception:  # noqa: BLE001 - an unjudgeable old record
                    # keeps its stored verdict rather than vanishing.
                    logging.getLogger(core.__name__).debug("ignored an error", exc_info=True)
                out.append({
                    "file": name, "label": r.get("label"),
                    "startedAt": r.get("startedAt"), "passed": verdict,
                    "verdictRestated": stale,
                    "storedPassed": r.get("passed"),
                    "elapsedS": r.get("elapsedS"), "secPerFile": r.get("secPerFile"),
                    "totalFiles": r.get("totalFiles"),
                    "driveFileWorkers": (r.get("config") or {}).get("driveFileWorkers"),
                    "fidelityPct": (r.get("acl") or {}).get("fidelityPct"),
                    "extraGrants": (r.get("acl") or {}).get("extraGrants"),
                    # From the re-judge above when it ran, so the reason a row
                    # reads FAIL is the reason the current gates give.
                    "failures": r.get("failures", []),
                    "migrateReturnCode": r.get("migrateReturnCode"),
                })
            except (OSError, ValueError):
                continue
        return out
    return await core._off_loop(_read)


@app.get("/api/v2/benchmark/running")
async def benchmark_running(op: core.Operator = core.Depends(core.operator)):
    """Is a benchmark in flight, and how far along?

    Read from the process table rather than a pidfile, which goes stale after
    a hard kill. The phase comes from which child process is alive, so it
    stays accurate even when the benchmark's own output was redirected
    somewhere this server cannot see.
    """
    # Operator tooling, same rule as the other status reads.
    core.require_reader(op)
    def _check() -> dict:
        ps = subprocess.run(["ps", "-eo", "pid=,etime=,args="],
                            capture_output=True, text=True).stdout
        lines = [ln.strip() for ln in ps.splitlines() if "grep" not in ln]

        found = None
        for line in lines:
            if "benchmark_run.py" in line:
                pid, etime, args = line.split(maxsplit=2)
                parts = args.split()
                label = parts[parts.index("--label") + 1] if "--label" in parts else ""
                found = {"running": True, "pid": int(pid), "label": label,
                         "elapsedS": core._etime_seconds(etime)}
                break
        if not found:
            return {"running": False}

        phase, phase_label = "starting", "Starting up"
        for key, needle, human in core._BENCH_PHASES:
            if any(needle in ln and "benchmark_run.py" not in ln for ln in lines):
                phase, phase_label = key, human
                break
        else:
            # Every child has exited but the parent is alive: it is scoring
            # the run. Saying "starting" there would be actively misleading
            # at the one moment the operator most wants to know it is nearly
            # done.
            if found["elapsedS"] > 30:
                phase, phase_label = "judging", "Judging the run"

        # Failures are counted from when this run started, not all-time.
        # audit_log survives reset_drive_ledger.py, so an unscoped count
        # shows yesterday's failures against today's run.
        started = time.gmtime(time.time() - found["elapsedS"])
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", started)
        found.update({"phase": phase, "phaseLabel": phase_label,
                      "phases": [p[0] for p in core._BENCH_PHASES],
                      "progress": cpdb.drive_migrated_counts(since_iso=since)})
        return found
    return await core._off_loop(_check)


@app.get("/api/v2/benchmark/ab")
async def benchmark_ab(op: core.Operator = core.Depends(core.operator)):
    """Progress and results of the A/B transfer benchmark (server_side against download_upload)."""
    core.require_reader(op)
    return await core._off_loop(core.ab_view, os.path.join(core.HERE, "logs", "ab_progress.json"), core.AB_RESULTS)
