"""
job_admission.py
=================
Cross-account resource admission for the shared-VPS hosting model.

webui.py's Job (seed/reset target) and api_server.py's detached _spawn()
(migrate/full-setup) are two separate OS processes -- an in-memory
Semaphore in one cannot see a job the other just launched. resources.py
sizes ONE job's worker pool to the whole machine's available RAM, with no
idea another account's job already claimed one; two tenants migrating at
once could both size up to a full pool against the same physical memory,
reproducing the exact swap-stall failure resources.py exists to prevent
for a single job.

The fix has to live somewhere both processes can see it -- migrations/
003_active_jobs.sql, a table in the shared control-plane migration.db.
SQLite's own locking does the actual cross-process coordination; nothing
in-memory is needed.

Scoped deliberately to the heavy, worker-pool-consuming operations only
(seed, reset target, migrate, full-setup) -- see the plan this was built
from. Lighter endpoints (benchmark, coverage, provision-users, ...) do not
call this and are unaffected.
"""

from __future__ import annotations

import logging
import json
import os
from datetime import datetime, timedelta, timezone

import control_plane_db as cpdb
from domain_guard import FINISHED  # noqa: F401 - how a refusal by finished() starts

log = logging.getLogger("job_admission")

# How many heavy jobs may run at once, across every account.
#
# This was 1 because resources.py sized a job's worker pool to the WHOLE
# machine: two tenants each claiming a full pool against the same 2.8 GB is
# not two migrations, it is the swap stall that module exists to prevent,
# twice. resources.recommend() now takes concurrent_jobs and divides the
# memory budget, which is what makes a number above 1 safe rather than
# optimistic -- so the two must move together. Raising this without that
# division re-creates the original failure exactly.
#
# Default 2: enough for a second tenant to run while one is in flight, on a
# box whose 8-worker pool becomes 4+4 rather than 8+8. Override with
# BITPORT_MAX_CONCURRENT_JOBS on a machine with room for more; every worker
# still costs MB_PER_WORKER of real memory.
def _job_cap() -> int:
    pinned = os.getenv("BITPORT_MAX_CONCURRENT_JOBS", "").strip()
    if pinned and pinned != "auto":
        return max(1, int(pinned))
    import resources
    return resources.auto_job_cap()


MAX_CONCURRENT_TENANT_JOBS = _job_cap()


# A second migration of the same account is refused, not queued: it is a duplicate click, not
# work waiting for a slot (api_server._run_admitted tells the two apart by this prefix).
ALREADY_RUNNING = "already running: "
LEDGER_WRITERS = frozenset({"migrate", "delta"})


# On a migration approved as finished: what only reads its Workspaces, or takes Bitport's own access away.
AFTER_APPROVAL = frozenset({"verify", "verify-tenant", "tally", "user-tally", "discover", "domain-rename", "teardown"})


def finished(account_id: int | None, job_name: str = "") -> str:
    """Why this job may not start on a migration approved as finished (starts with FINISHED), or "". Refused for good,
    so no caller queues it. Read afresh: the job may be the first after an approval was given or taken back."""
    if account_id is None or job_name in AFTER_APPROVAL:
        return ""
    import domain_guard
    domain_guard.forget_finished()
    return domain_guard.finished(account_id=account_id)


CAPACITY_FULL = "capacity is full"
EXCLUSIVE = frozenset({"verify", "user-profiles", "provision-users", "mirror"})


def _account_refusal(running: list[str], job_name: str, exclusive=EXCLUSIVE) -> str:
    """Why this account's running jobs keep `job_name` out, or "". One rule for a job the UI starts and one started
    from a terminal: a terminal Delta was admitted beside the same account's migration (lesson 157)."""
    # One job of a name per account: release() frees by (name, account), so a second copy's exit freed
    # the first's slot. The hourly DMS retry started a pipeline every hour for 30 h (a. -> b., 11 Dec 2026),
    # each waiting on the console lock the first held.
    if job_name in running:
        return f"{ALREADY_RUNNING}a {job_name} is already running for this account"
    # Two runs that write this account's ledger and target never overlap: a double click on
    # Run full migration started two full runs of account 3 72 s apart (2026-11-02), both
    # creating the same 42 target accounts (23 x 409) and both walking the same Drive.
    writer = next((r for r in running if r in LEDGER_WRITERS), None)
    if writer and job_name in LEDGER_WRITERS:
        return f"{ALREADY_RUNNING}a {writer} is already running for this account"
    if running and (job_name in exclusive or any(r in exclusive for r in running)):
        return "this account has a job running; verification and repairs wait for it"
    return ""


def try_admit(account_id: int | None, job_name: str, pid: int | None = None) -> tuple[bool, str]:
    """Reserve one of the MAX_CONCURRENT_TENANT_JOBS slots, or refuse.

    BEGIN IMMEDIATE forces the count-then-insert to happen as one atomic
    unit -- without it, two requests racing on the plain SELECT-then-INSERT
    sequence could both read the same under-the-cap count and both insert,
    letting the cap through by exactly the race this function exists to
    close.
    """
    reap_dead()
    why = finished(account_id, job_name)
    if why:
        return False, why
    with cpdb.rw() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # A verifier may now repair a finished user. Serialize it against
        # every other job for this account, atomically with admission.
        same_account = conn.execute(
            "SELECT job_name FROM active_jobs WHERE account_id IS ?", (account_id,)).fetchall()
        why = _account_refusal([r[0] for r in same_account], job_name)
        if why:
            conn.rollback()
            return False, why
        count = conn.execute("SELECT COUNT(*) FROM active_jobs").fetchone()[0]
        if job_name == "mirror":
            import background_delta
            if background_delta.config(account_id).get("background") and (
                    count or conn.execute("SELECT 1 FROM job_queue WHERE status IN ('queued','running') AND job_name!='mirror' LIMIT 1").fetchone()):
                conn.rollback()
                return False, "background delta waits for foreground migrations, verification and queued work"
        if count >= MAX_CONCURRENT_TENANT_JOBS:
            conn.rollback()
            return False, (f"{CAPACITY_FULL} -- another job is already "
                           "running; try again shortly")
        conn.execute(
            "INSERT INTO active_jobs (account_id, job_name, pid) VALUES (?,?,?)",
            (account_id, job_name, pid),
        )
    return True, ""



def _alive(pid: int | None) -> bool:
    """Is that process still on this box?"""
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True          # exists, owned by somebody else
    return True


def reap_dead(grace_seconds: int = 120) -> int:
    """Free slots whose process is gone, and report how many.

    The slot was released by a daemon thread inside the API server that
    waited on the subprocess. Deploying restarts that server, so the waiter
    died while the job it was watching carried on -- and the row stayed
    forever. Live, a finished delta left (7, 'delta') sitting in the table:
    Repair stayed disabled behind "runs when the migration finishes" and the
    next launch would have been refused for capacity, with nothing running.

    A row is reaped when its pid is gone. Rows with no pid yet are left
    alone for grace_seconds, because that is the window between admission
    and the pid being recorded -- reaping those immediately would free the
    slot of a job that is still starting up.
    """
    cutoff = (datetime.now(timezone.utc)
              - timedelta(seconds=grace_seconds)).strftime(
                  "%Y-%m-%dT%H:%M:%S.000Z")
    # Read first: this runs every second, and a write lock taken to find nothing
    # to reap is most of an idle API's database work. A row is deleted only if
    # its pid is still the one judged dead, so one that just recorded its pid stays.
    with cpdb.ro() as conn:
        rows = conn.execute("SELECT id, pid, started_at FROM active_jobs").fetchall()
    dead = []
    for r in rows:
        if r["pid"] is None:
            # Still inside the launch window: leave it alone.
            if (r["started_at"] or "") >= cutoff:
                continue
        elif _alive(r["pid"]):
            continue
        dead.append((r["id"], r["pid"]))
    removed = 0
    if dead:
        with cpdb.rw() as conn:
            for rid, pid in dead:
                removed += conn.execute(
                    "DELETE FROM active_jobs WHERE id=? AND pid IS ?", (rid, pid)).rowcount
    if removed:
        log.warning("reaped %d stale job slot(s) whose process was gone",
                    removed)
    return removed


def record_pid(account_id: int | None, job_name: str, pid: int) -> None:
    """Attach the real pid to the slot reserved a moment ago.

    try_admit runs before Popen, so it has no pid to store; without this the
    column stays NULL and nothing can ever tell whether the slot is live.

    Exactly one row: an unbounded UPDATE stamped every pending reservation
    for that pair with the same pid, which made two different jobs look like
    one process.
    """
    with cpdb.rw() as conn:
        conn.execute(
            "UPDATE active_jobs SET pid=? WHERE id = ("
            "  SELECT id FROM active_jobs WHERE account_id IS ? "
            "   AND job_name=? AND pid IS NULL ORDER BY id LIMIT 1)",
            (pid, account_id, job_name))


# How many times the supervisor may resume one wedged job before leaving it
# down for a person. A run that wedges on its own first item would otherwise
# relaunch for ever, burning the tenant's API quota to make no progress.
MAX_RESUMES = int(os.getenv("JOB_MAX_RESUMES", "3"))


def _ensure_then_column(conn) -> None:
    if "then_json" not in {r[1] for r in conn.execute("PRAGMA table_info(active_jobs)")}:
        conn.execute("ALTER TABLE active_jobs ADD COLUMN then_json TEXT")


def record_launch(account_id: int | None, job_name: str, pid: int,
                  argv: list[str], cwd: str, then: list[str] | None = None) -> str | None:
    """Store what it would take to start this job again and return its admission time.

    The supervisor can kill a wedged run and free its slot, but until this
    existed nothing could resume it: the argv lived only in the API process
    that spawned it, and that process had usually been restarted by a deploy
    long before the stall was noticed. So an unattended migration that
    wedged at 3am stayed down until somebody looked.

    Same one-row discipline as record_pid -- an unbounded UPDATE would stamp
    every pending reservation for the pair with this argv.
    """
    with cpdb.rw() as conn:
        conn.execute(
            "UPDATE active_jobs SET pid=?, argv=?, cwd=? WHERE id = ("
            "  SELECT id FROM active_jobs WHERE account_id IS ? "
            "   AND job_name=? AND (pid IS NULL OR pid=?) ORDER BY id LIMIT 1)",
            (pid, json.dumps(list(argv)), cwd, account_id, job_name, pid))
        if then:
            # What runs after it, kept with the job: the API's waiter thread dies with the API, and a job
            # still running after a restart is reattached from this (api_server._reattach_follow_ons).
            _ensure_then_column(conn)
            conn.execute("UPDATE active_jobs SET then_json=? WHERE pid=? AND job_name=?",
                         (json.dumps(list(then)), pid, job_name))
        row = conn.execute(
            "SELECT started_at FROM active_jobs WHERE account_id IS ? AND job_name=? "
            "AND pid=? ORDER BY id LIMIT 1", (account_id, job_name, pid)).fetchone()
        return row["started_at"] if row else None


def with_follow_ons() -> list[dict]:
    """Every admitted job that has follow-ons waiting on it: account, name, pid, argv, start, follow-ons."""
    with cpdb.rw() as conn:
        _ensure_then_column(conn)
        rows = conn.execute("SELECT account_id, job_name, pid, argv, started_at, then_json FROM active_jobs "
                            "WHERE then_json IS NOT NULL AND pid IS NOT NULL").fetchall()
    return [{"account_id": r["account_id"], "job_name": r["job_name"], "pid": r["pid"],
             "argv": json.loads(r["argv"] or "[]"), "started_at": r["started_at"],
             "then": json.loads(r["then_json"])} for r in rows]


def resumable(job: dict) -> tuple[list[str] | None, str | None]:
    """The argv and cwd to relaunch this job with, or (None, None).

    None means "not resumable", which is the honest answer for a run started
    from a terminal: its slot is recorded but its command was never ours to
    reproduce, and inventing one would run something the operator did not
    ask for.
    """
    raw = job.get("argv")
    if not raw:
        return None, None
    try:
        argv = json.loads(raw)
    except (TypeError, ValueError):
        return None, None
    if not isinstance(argv, list) or not argv:
        return None, None
    return [str(a) for a in argv], job.get("cwd") or None


def note_resume(job_id: int) -> int:
    """Count one resume against this job's budget, and return the new total."""
    with cpdb.rw() as conn:
        conn.execute(
            "UPDATE active_jobs SET resumes = COALESCE(resumes,0) + 1 "
            "WHERE id=?", (job_id,))
        row = conn.execute(
            "SELECT resumes FROM active_jobs WHERE id=?", (job_id,)).fetchone()
    return int(row["resumes"]) if row else 0


def adopt_or_admit(account_id: int | None, job_name: str,
                   pid: int) -> tuple[bool, str]:
    """Take over the slot our launcher already reserved, or reserve one.

    A run started from the web UI is admitted twice: once by the API server
    before it spawns the process, and once by the process itself on the way
    in. Live, one migration held both rows of a two-job cap -- so nothing
    else could run on the box, and the Repair button stayed disabled behind
    "a migration is running" with one migration running.

    A run started from a terminal has no launcher, finds nothing to adopt,
    and reserves a slot exactly as before.
    """
    why = finished(account_id, job_name)
    if why:
        return False, why
    with cpdb.rw() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT id FROM active_jobs WHERE account_id IS ? AND job_name=? "
            "  AND (pid = ? OR pid IS NULL) ORDER BY id LIMIT 1",
            (account_id, job_name, pid)).fetchone()
        if existing is not None:
            conn.execute("UPDATE active_jobs SET pid=? WHERE id=?",
                         (pid, existing["id"]))
            return True, ""
        # A terminal-launched profile sync must obey the same account lock.
        other = conn.execute("SELECT job_name, pid FROM active_jobs WHERE account_id IS ?", (account_id,)).fetchall()
        # The job that started this one is not in its way: full setup creates the accounts itself (lesson 172).
        parent = os.getppid()
        why = _account_refusal([r[0] for r in other if r["pid"] != parent
                                and (r["pid"] is None or _alive(r["pid"]))], job_name,
                               EXCLUSIVE - {"mirror"})      # a terminal run beside a mirror stays the operator's call
        if why:
            conn.rollback()
            return False, why
        count = conn.execute("SELECT COUNT(*) FROM active_jobs WHERE pid IS NOT ?", (parent,)).fetchone()[0]
        if count >= MAX_CONCURRENT_TENANT_JOBS:
            conn.rollback()
            return False, (f"{CAPACITY_FULL} -- another job is already "
                           "running; try again shortly")
        conn.execute(
            "INSERT INTO active_jobs (account_id, job_name, pid) VALUES (?,?,?)",
            (account_id, job_name, pid))
    return True, ""

def list_active() -> list[dict]:
    """Every row in the admission table right now -- the one place that
    actually knows what's occupying the single shared slot, regardless of
    which account is asking. Confirmed live: a UI that only checks its own
    account's job state (webui.py's per-account Job, full_setup_status's
    ps scan) shows nothing running for account B while account A's seed
    job is the very thing making account B's own launch attempt come back
    "capacity is full" -- there was no view of the table this function
    reads that could have shown that.
    """
    with cpdb.ro() as conn:
        rows = conn.execute(
            "SELECT * FROM active_jobs ORDER BY started_at").fetchall()
    keep = ("account_id", "job_name", "pid", "started_at", "stop_asked_at", "argv")
    return [{k: r[k] for k in keep if k in r.keys()} for r in rows]


def note_stop(pid: int) -> None:
    """A Stop was sent to this job: remembered on its own row, so the next Stop --
    from any page, browser or either server -- forces it. Advisory: never raises."""
    try:
        with cpdb.rw() as conn:
            conn.execute(
                "UPDATE active_jobs SET stop_asked_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') "
                "WHERE pid=? AND stop_asked_at IS NULL", (pid,))
    except Exception:      # noqa: BLE001 - the stop itself already went out
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)


def stop_asked(pid: int | None) -> bool:
    """Has this running job already been asked to stop? Then a further Stop forces."""
    if not pid:
        return False
    try:
        with cpdb.ro() as conn:
            return conn.execute("SELECT 1 FROM active_jobs WHERE pid=? AND stop_asked_at "
                                "IS NOT NULL", (pid,)).fetchone() is not None
    except Exception:      # noqa: BLE001 - not knowing is a polite stop, as before
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return False



def is_live(job: dict, grace_seconds: int = 120) -> bool:
    """Is this row's process actually still here?

    Separate from reap_dead because a read must not delete: list_active is
    "every row in the table", and callers test it with synthetic pids. A
    reader filters with this; only try_admit and startup remove rows.
    """
    pid = job.get("pid")
    if pid is None:
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(seconds=grace_seconds)).strftime(
                      "%Y-%m-%dT%H:%M:%S.000Z")
        return (job.get("started_at") or "") >= cutoff
    return _alive(pid)

def release_own(account_id: int | None, job_name: str) -> None:
    """A job's own release at its exit: leaves a row whose follow-ons a launcher still has to run. That
    launcher's waiter -- or, after an API restart, the next start's reattach -- records the exit, frees the
    slot and runs the follow-ons or resumes a memory pause. Deleted here, an API restart inside the reattach
    poll lost the exit entirely: no record, no resume (fableplan2 VM, 29 Nov 2026, F-api)."""
    with cpdb.rw() as conn:
        _ensure_then_column(conn)
        conn.execute("DELETE FROM active_jobs WHERE job_name=? AND account_id IS ? AND then_json IS NULL",
                     (job_name, account_id))


def release(account_id: int | None, job_name: str) -> None:
    """Free the slot try_admit reserved. Safe to call even if admission was
    never actually granted (e.g. a caller that admits then fails before
    starting the process) -- DELETE of a row that was never inserted is a
    no-op, not an error.

    account_id IS ? (not =) because SQL's own `NULL = NULL` is never true --
    the operator's own jobs (account_id=None) need to release correctly too,
    not just a billed client's.
    """
    with cpdb.rw() as conn:
        conn.execute(
            "DELETE FROM active_jobs WHERE job_name=? AND account_id IS ?",
            (job_name, account_id),
        )


TUNING_FILE = os.getenv("BITPORT_TUNING_FILE", "/etc/bitport/tuning.env")


def with_tuning(env: dict[str, str] | None) -> dict[str, str] | None:
    """The tuning file, read at EVERY launch and laid over the job's environment (lesson 4: a worker count set in
    the unit's env took effect only after an API restart, which never happens during a run). KEY=value lines,
    root-only; its values win, being the operator's latest word. No file: the environment exactly as before."""
    try:
        with open(TUNING_FILE, encoding="utf-8") as fh:
            tuning = dict(line.strip().split("=", 1) for line in fh
                          if "=" in line and not line.lstrip().startswith("#"))
    except OSError:
        return env
    tuning = {k.strip(): v.strip() for k, v in tuning.items() if k.strip()}
    return {**(env if env is not None else os.environ), **tuning} if tuning else env
