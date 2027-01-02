"""final_checks.py -- the checks after a migration, as one resumable workflow.

What P5.7 ran by hand from box scripts (a. -> b., 12-13 Dec 2026), in one order a person no longer has to remember:
a Delta, Google's import catch-up, the proven link-mail holds cleared, a full unsampled one-to-one check with its repair,
the duplicate purge from that check's findings, the tally, the parity gate, a re-check of whoever is not at parity, and
the gate again. Temporal's pattern on Bitport's own records: each step is a phase in run_phases, saved as it ends, so a
start after a crash, a Stop or a reboot resumes at the first step not DONE; a step that waits (the DMS until Google says it
is done) holds no slot of its own. Every error stops the workflow (the live-run rule); starting it again resumes there.

Each job a step launches takes the account's job slot exactly as the API would (job_admission), so the workflow never
runs beside a migration of the same account. Deletions stay where they were: the purge refuses any target that is not a
declared sandbox, and on a client's tenant that step only names what a person must decide.

Run: python final_checks.py --account-id N   (POST /api/v2/final-checks starts it from Migration detail).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
STEPS = ("delta", "dms", "holds", "verify", "purge", "tally", "gate", "recheck", "gate_again")
VERIFY_WORKERS = os.getenv("FINAL_CHECKS_VERIFY_WORKERS", "16")      # P5.7: 300 users in 2 h 16 min at 16
DELTA_DAYS = os.getenv("FINAL_CHECKS_DELTA_DAYS", "7")


class StepFailed(RuntimeError):
    pass


def _say(msg: str) -> None:
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), msg, flush=True)


def _job(aid: int, name: str, argv: list[str], env: dict) -> int:
    """One child job under the account's admission slot, its own log, as the API launches it."""
    import job_admission
    while True:
        ok, why = job_admission.try_admit(aid, name)
        if ok:
            break
        if why.startswith(job_admission.FINISHED):
            raise StepFailed(why)
        _say(f"{name} waits for this account's job slot")
        time.sleep(60)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    log = os.path.join(HERE, "logs", "jobs", str(aid), "runs", f"{name}.{stamp}.log")
    os.makedirs(os.path.dirname(log), exist_ok=True)
    try:
        with open(log, "a") as out:
            out.write(f"=== run started {stamp}: {name} (final checks) ===\n")
            out.flush()
            p = subprocess.Popen(argv, env=env, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=HERE)
        job_admission.record_launch(aid, name, p.pid, argv, HERE)
        _say(f"{name} started pid {p.pid}; log {os.path.relpath(log, HERE)}")
        return p.wait()
    finally:
        job_admission.release(aid, name)


def _env(aid: int, db_path: str, **extra) -> dict:
    return {**os.environ, "MIGRATION_DB": db_path, **extra}


# -- the steps: each returns a one-line note, or raises StepFailed -------------------------------------------------
def step_delta(ctx) -> str:
    from api_server import _account_argv, _mail_plan, PY
    from config import Settings
    services, plan_env, ordered = _mail_plan(["all"], "split", Settings(account_id=ctx["aid"]).rewrite_drive_links)
    argv = ([PY, "main.py"] + _account_argv(ctx["aid"]) + ["delta", "--services", ",".join(services), "--days", DELTA_DAYS]
            + (["--ordered"] if ordered else []))
    rc = ctx["job"](ctx["aid"], "delta", argv, _env(ctx["aid"], ctx["db"], **(plan_env or {})))
    if rc:
        raise StepFailed(f"the Delta exited {rc}")
    return "Delta over the last %s days, every service, split mail" % DELTA_DAYS


def step_dms(ctx) -> str:
    import webui
    from api_server import _export_identities_csv, PY
    from config import Settings
    st = Settings(account_id=ctx["aid"])
    if getattr(st, "source_auth", "key") == "user":
        return "without an administrator of the old Workspace there is no import by Google: every email went with the Delta"
    env = webui._dms_env(ctx["aid"])
    if not env.get("DWD_PASSWORD"):
        raise StepFailed("no Admin console login on this box for the target admin: Google's import cannot be started")
    csv_path, n = _export_identities_csv(ctx["aid"])
    argv = [PY, "dms_pipeline.py", "--account-id", str(ctx["aid"]), "--identities", csv_path, "--watch", "720",
            "--until-done", "4320", "--timeout", "200", "--source-domain", st.source_domain, "--target-admin", st.target_admin]
    if st.source_admin:
        argv += ["--source-admin", st.source_admin]
    rc = ctx["job"](ctx["aid"], "dms", argv, {**env, "MIGRATION_DB": ctx["db"]})
    if rc:
        raise StepFailed(f"Google's import catch-up exited {rc}: read its log for the mailbox it names")
    return f"Google's import caught up for {n} mailboxes"


def step_holds(ctx) -> str:
    import repair
    from db import MigrationDB
    d = MigrationDB(ctx["db"])
    try:
        out = repair.clear_proven_split_holds(d, apply=True)
    finally:
        d.close()
    return f"proven link-mail holds cleared: {json.dumps(out, default=str)[:200]}"


def _verify(ctx, users: list[str]) -> int:
    from api_server import _account_argv, PY
    argv = [PY, "verify_sample.py"] + _account_argv(ctx["aid"]) + ["--limit", "0", "--repair-after-user"]
    for u in users:
        argv += ["--user", u]
    return ctx["job"](ctx["aid"], "verify", argv, _env(ctx["aid"], ctx["db"], VERIFY_MAX_WORKERS=VERIFY_WORKERS))


def step_verify(ctx) -> str:
    rc = _verify(ctx, [])
    if rc:
        raise StepFailed(f"the full one-to-one check exited {rc}")
    return f"every user compared item by item ({VERIFY_WORKERS} at a time), supported differences repaired"


def step_purge(ctx) -> str:
    from api_server import PY
    argv = [PY, os.path.join("scripts", "ops", "purge_trash_duplicates.py"), "--account-id", str(ctx["aid"]), "--apply"]
    p = subprocess.run(argv, env=_env(ctx["aid"], ctx["db"]), cwd=HERE, capture_output=True, text=True, timeout=6 * 3600)
    last = (p.stdout.strip().splitlines() or [""])[-1]
    if p.returncode:
        # The purge refuses a target that is not a declared sandbox: a client's duplicates are a person's decision.
        return f"not purged ({(p.stdout + p.stderr).strip().splitlines()[-1][:160] if (p.stdout + p.stderr).strip() else p.returncode})"
    return f"duplicate copies the import left: {last[:200]}"


def step_tally(ctx) -> str:
    from api_server import _account_argv, PY
    rc = ctx["job"](ctx["aid"], "user-tally", [PY, "tally.py"] + _account_argv(ctx["aid"]), _env(ctx["aid"], ctx["db"]))
    if rc:
        raise StepFailed(f"the tally exited {rc}")
    return "every user counted on both tenants"


def _gate(ctx) -> dict:
    import parity_gate
    return parity_gate.record(ctx["aid"], ctx["db"])


def step_gate(ctx) -> str:
    g = _gate(ctx)
    ctx["not_at_parity"] = sorted(u for u, v in (g.get("perUser") or {}).items() if v != "PARITY")
    return f"{g['verdict']}: {g['usersAtParity']} of {g['users']} at parity"


def step_recheck(ctx) -> str:
    users = ctx.get("not_at_parity")
    if users is None:                                   # resumed past the gate: read the gate it left
        import parity_gate
        latest = json.loads((parity_gate.HERE / "logs" / "reports" / str(ctx["aid"]) / "parity-gate-latest.json").read_text())
        users = sorted(u for u, v in (latest.get("perUser") or {}).items() if v != "PARITY")
    if not users:
        return "nobody to re-check"
    rc = _verify(ctx, users)
    if rc:
        raise StepFailed(f"the re-check exited {rc}")
    return f"{len(users)} user(s) re-checked after the purge and repairs"


def step_gate_again(ctx) -> str:
    g = _gate(ctx)
    left = sorted({d.get("kind") for d in g.get("differences") or []})
    return (f"{g['verdict']}: {g['usersAtParity']} of {g['users']} at parity"
            + (f"; left for a person: {', '.join(left)}" if left else ""))


STEP_FN = {"delta": step_delta, "dms": step_dms, "holds": step_holds, "verify": step_verify, "purge": step_purge,
           "tally": step_tally, "gate": step_gate, "recheck": step_recheck, "gate_again": step_gate_again}


def running(db_path: str) -> int | None:
    """The pid of this account's final checks while they run, else None: the newest run record is this workflow's, its
    process lives, and a step is not DONE yet."""
    import sqlite3
    import run_phases
    try:
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10) as conn:
            rec = run_phases.latest(conn)
    except sqlite3.Error:
        return None
    if not rec or [p["name"] for p in rec["phases"]] != list(STEPS) or rec["state"] == run_phases.DONE or not rec["pid"]:
        return None
    try:
        os.kill(int(rec["pid"]), 0)
    except (OSError, ValueError):
        return None
    return int(rec["pid"])


def run(aid: int, db_path: str, steps=None, job=_job) -> int:
    """Run (or resume) the workflow. 0 when every step is DONE, 1 when one failed (it stays FAILED; run again to resume)."""
    import run_phases
    from db import MigrationDB
    steps = steps or STEP_FN
    d = MigrationDB(db_path)
    try:
        rec = run_phases.begin(d, list(steps), follow_ons=[], pid=os.getpid())
    finally:
        d.close()
    ctx = {"aid": aid, "db": db_path, "job": job}
    for name, fn in steps.items():
        d = MigrationDB(db_path)
        try:
            if run_phases.is_done(d, rec, name):
                _say(f"{name}: done earlier, skipped")
                continue
            run_phases.set_state(d, rec, name, run_phases.RUNNING)
        finally:
            d.close()
        _say(f"{name}: started")
        try:
            note, state = fn(ctx), run_phases.DONE
        except Exception as exc:      # noqa: BLE001 - every error stops the workflow, named in its phase
            note, state = f"{type(exc).__name__}: {str(exc)[:300]}", run_phases.FAILED
        d = MigrationDB(db_path)
        try:
            run_phases.set_state(d, rec, name, state, note)
        finally:
            d.close()
        _say(f"{name}: {state} -- {note}")
        if state == run_phases.FAILED:
            return 1
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--account-id", type=int, required=True)
    args = ap.parse_args(argv)
    from config import Settings
    st = Settings(account_id=args.account_id)
    return run(args.account_id, st.db_path)


if __name__ == "__main__":
    sys.exit(main())
