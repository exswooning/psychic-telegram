"""Processes started outside this web UI (moved out of webui.py by concern, 16 Dec 2026).

Functions only: classes and state stay in webui and every one of its names is reached through `core`, so a test
that monkeypatches webui still reaches them. Imported by webui where this section was."""
from __future__ import annotations

import fleet_agent
import job_admission
import logging
import os
import re
import subprocess
import time

import webui as core


def _process_output_tail(pid: int, name: str = "",
                         account_id: int | None = None) -> list[str]:
    """The last _EXT_TAIL_LEN lines of a process's own output, or [] when
    this process genuinely cannot see it.

    Resolution order, most-specific first:
      1. /proc/<pid>/fd/1, when stdout is redirected to a real file -- the
         normal shape for a migrate run over SSH, and (since Job.start()
         stopped using a pipe) for anything this server launched too.
      2. This job name's own on-disk transcript, which covers a job whose
         fd/1 is a now-dead pipe from a PREVIOUS server process.
      3. Nothing.

    Step 3 used to be "fall back to migration.log" -- confirmed live to be
    actively misleading rather than merely unhelpful: a running seed's
    stdout was an orphaned pipe, so the UI served a THREE-DAY-OLD log from
    an unrelated migrate run as that seed's live output, with no indication
    anything was wrong. An honest empty result lets the caller say "no
    output available" instead of showing a different job's history as if it
    were this one's.
    """
    path = None
    try:
        tgt = os.readlink(f"/proc/{pid}/fd/1")
        if os.path.isabs(tgt) and os.path.exists(tgt):
            path = tgt
    except OSError:
        pass
    if path is None and name:
        candidate = core.job_log_path(account_id, name)
        if os.path.exists(candidate):
            path = candidate
    if path is None:
        return []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = [ln.rstrip("\n") for ln in fh.readlines()[-core._EXT_TAIL_LEN:]]
    except OSError:
        return []
    # Same filter Job._ingest_new_lines applies to a job this process owns.
    # Without it the two paths disagree about what a transcript contains,
    # and a detached run's feed opens with a five-line google FutureWarning
    # before any of its actual output.
    return [ln for ln in lines
            if "FutureWarning" not in ln and "warnings.warn" not in ln]


def _external_processes() -> list[dict]:
    """Running migration processes this webui did not start, as
    {pid, elapsed, name}. A migrate always sorts first so a seed running in
    another tab never hides the real migration."""
    try:
        out = subprocess.run(["ps", "-eo", "pid=,etimes=,args="],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:  # noqa: BLE001 - ps missing means nothing external running
        return []
    found: list[dict] = []
    own = str(os.getpid())
    shells = {"bash", "sh", "zsh", "dash", "fish", "-bash", "-sh", "-zsh", "-dash"}
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        pid, etimes, args = parts
        if pid == own:
            continue
        # A `bash -c "… main.py migrate …"` wrapper would otherwise look
        # exactly like a second migration. Only the real program token counts.
        if args.split(None, 1)[0] in shells:
            continue
        try:
            elapsed = int(etimes)
        except ValueError:
            continue
        # (?:^|[\s/]), not (?:^|/) -- Job.start() invokes every one of these
        # as [PY, "seed_sandbox.py", ...] (interpreter and script as
        # separate argv elements), so the real `ps` line always reads
        # "...python seed_sandbox.py ...": the script name is preceded by a
        # SPACE, never a "/". The slash-only version only ever matched a
        # direct path invocation ("/root/migration/seed_sandbox.py"), which
        # is not what this process actually launches -- confirmed live,
        # this silently never matched a single real seed/reset-target run,
        # so _external_processes() always reported none of them as
        # running. Same fix the main.py branch just below already has.
        name = next((label for script, label in core._EXT_SCRIPTS.items()
                     if re.search(r"(?:^|[\s/])" + re.escape(script) + r"(?:\s|$)",
                                  args)), None)
        if name is None:
            # Not "the token after main.py": that is a FLAG whenever one
            # is passed -- api_server launches as
            #   main.py --account-id 7 migrate --services drive,gmail
            name = fleet_agent.main_command(args)
        if name is None:
            continue
        # A run for chosen users (--user ...) is measured against those users, not
        # the tenant: live, 2 users of 300 read 0% for the whole of their run.
        acct = re.search(r"--account-id[=\s]+(\d+)", args)
        found.append({"pid": int(pid), "elapsed": elapsed, "name": name,
                      "users": re.findall(r"--user[=\s]+(\S+)", args),
                      "account": int(acct.group(1)) if acct else None})
    if any(j["account"] is None for j in found):
        try:
            owners = {r["pid"]: r["account_id"] for r in job_admission.list_active() if r.get("pid")}
        except Exception:  # noqa: BLE001 - unknown stays unknown, and only a superadmin may stop that
            owners = {}
        for j in found:
            j["account"] = j["account"] if j["account"] is not None else owners.get(j["pid"])
    found.sort(key=lambda x: (x["name"] != "migrate", -x["elapsed"], x["pid"]))
    return found


# job_admission.py job names this process itself admits (see get_job()'s own
# /api/seed, /api/reset_target, /api/reset_drive_ledger call sites) -- the
# only ones _reconcile_active_jobs() below has any business releasing.
def _discover_env(body: dict, env: dict) -> tuple[dict, str | None]:
    """The discover action's one per-run setting, DISCOVERY_WORKERS, or why not."""
    raw = body.get("workers")
    if raw in (None, ""):
        return env, None
    try:
        n = int(raw)
    except (TypeError, ValueError):
        n = 0
    if not 1 <= n <= 64:
        return env, "workers must be 1-64"
    return {**env, "DISCOVERY_WORKERS": str(n)}, None


def stoppable_by(pid: int, may_open) -> str:
    """Why this pid may not be stopped by the caller, or "". It must be a job of Bitport's, and of a migration the
    caller may open: any admin login could signal any process on the box, another client's run included."""
    job = next((j for j in core._external_processes() if j["pid"] == pid), None)
    owner = (job or {}).get("account")
    if owner is None:
        row = next((r for r in job_admission.list_active() if r.get("pid") == pid), None)
        if not job and not row:
            return f"pid {pid} is not a migration job"
        owner = (row or {}).get("account_id")
    return "" if may_open(owner) else "that job belongs to another account"


def _external_stop_targets(jobs: list[dict], want) -> list[dict]:
    """Which listed external process(es) a Stop is for: the caller's own pid,
    or -- for an older client that sends none -- the one /api/job describes
    (jobs[0]). Never every listed process: with tally.py listed, one account's
    tally Stop would have stopped another account's migration too."""
    if want is not None:
        return [j for j in jobs if str(j["pid"]) == str(want)]
    return jobs[:1]


def _reconcile_active_jobs() -> None:
    """Startup only: this process's own JOBS dict always starts empty, so
    any job_admission.py row for a job type THIS process owns is orphaned
    UNLESS the underlying child (protected from the restart itself by
    KillMode=process) is still actually alive.

    Confirmed live: a restart mid-seed left job_admission showing a seed
    admitted forever -- the real seed_sandbox.py process had long since
    exited, nothing in the new process ever calls release() for a job it
    never started, and job_admission.MAX_CONCURRENT_TENANT_JOBS=1 meant
    that phantom row permanently wedged the whole box at zero capacity --
    every subsequent seed/migrate/full-setup attempt, from any account,
    refused with "capacity is full" for a job that was not running at all.

    Startup-only, not polled: this state can only go stale exactly AT a
    restart, never in between -- reconciling on every request would just
    be a `ps` scan nothing between restarts could ever change the answer to.
    """
    try:
        active = job_admission.list_active()
    except Exception:  # noqa: BLE001 - best-effort, must not block startup
        logging.getLogger(core.__name__).debug("ignored an error", exc_info=True)
        return
    running = {p["name"]: p for p in core._external_processes()}
    for row in active:
        name = row.get("job_name")
        if name not in core._OWNED_JOB_NAMES:
            continue
        proc = running.get(name)
        if proc is None:
            job_admission.release(row.get("account_id"), name)
            print(f"released orphaned job_admission row: account={row.get('account_id')} "
                  f"job={name!r} (no matching process found at startup)", flush=True)
            continue
        # Still running: re-attach the row to it. The row this process
        # inherited was written before record_pid existed here, so its pid
        # is NULL -- and is_live() reads a pid-less row as dead once it is
        # 120s old, which reaped the admission of a job that was plainly
        # still going. That emptied Running Now, lifted the one-job cap,
        # and hid the job from job_supervisor, all while it worked.
        try:
            job_admission.record_pid(row.get("account_id"), name, proc["pid"])
            print(f"re-adopted running job: account={row.get('account_id')} "
                  f"job={name!r} pid={proc['pid']}", flush=True)
        except Exception as exc:  # noqa: BLE001 - never block startup
            print(f"could not re-adopt {name!r}: {exc}", flush=True)


def _external_job_snapshot(since: int = 0) -> dict | None:
    """A Job.snapshot()-shaped view of the primary external process, or None
    when nothing is running outside the webui. progressPct/eta reuse the same
    ledger-backed math a webui-launched migrate gets.

    `since` is honoured exactly as Job.snapshot() honours it: the caller's
    own cursor into the transcript. This used to keep a single module-level
    "what did I last send" per pid and return the diff against it, which
    made the response depend on who polled last rather than on who is
    asking -- so a browser opening the page fresh (since=0) received zero
    lines, because an earlier poll in the same server process had already
    "consumed" them. Confirmed live: a real seed's 21-line transcript was
    on disk and resolvable, and a new client still rendered an empty feed.
    Slicing by the caller's own cursor is both correct for concurrent
    clients and the same contract the managed path already had.
    """
    jobs = core._external_processes()
    if not jobs:
        return None
    job = jobs[0]
    # name/account passed to _process_output_tail below: lets the fallback find this
    # job's own on-disk transcript when fd/1 is a dead pipe left by a previous server
    # process. That account is the legacy slot deliberately -- _external_processes() is
    # a machine-wide ps scan with no account context of its own (see _job_snapshot's
    # `external` flag), and JOBS[None] is where a detached run's log lands regardless of
    # whose migration.db it will read from.
    #
    # The PROGRESS fraction is a different question, and does have an answer:
    # job_admission's own table records which account admitted this exact pid (api_server's
    # migrate_start does, even though it never touches webui.py's Job class at all), so it
    # is looked up here rather than left at the legacy default. Confirmed live: a real,
    # healthy multi-hour migration read "--" for Progress and ETA the whole time it ran,
    # because nothing before this read the legacy ledger's empty fraction as though it
    # were this account's.
    try:
        pid_int = int(job["pid"])
        owner = next((r["account_id"] for r in job_admission.list_active()
                     if r.get("pid") == pid_int), None)
    except Exception:      # noqa: BLE001 - advisory only; the legacy default still works
        owner = None
    tail = core._process_output_tail(job["pid"], job["name"], None)
    lines = tail[since:] if since < len(tail) else []
    pct, eta = core._job_progress(job["name"], tail, job["elapsed"], owner, job.get("users"))
    return {
        "name": job["name"],
        "running": True,
        "rc": None,
        "elapsed": job["elapsed"],
        "total": len(tail),
        "lines": lines,
        "progressPct": pct,
        "etaSeconds": eta,
        "detached": True,
        "pid": job["pid"],
        "pids": [j["pid"] for j in jobs],
        # Which users this run is for, and since when -- so the run's detail can
        # show THIS run, not the whole account's ledger (live: 1.6M "expected"
        # items for a one-user run).
        "users": job.get("users") or [],
        "startedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - job["elapsed"])),
    }


def _job_snapshot(account_id: int | None, since: int,
                  want: str | None = None) -> dict:
    """/api/job's own logic, pulled out so it's callable without an HTTP
    request -- see the `external` field's own purpose below.

    external: true means this is NOT account_id's own job.
    _external_job_snapshot() is a system-wide ps scan with no concept of
    which account started what, so a job admitted under a DIFFERENT
    account shows up here identically to the caller's own (same "seed"/
    name, no account info at all). Confirmed live: a fresh account with
    nothing of its own running saw another account's real seed job here,
    Stop button included -- this flag is what lets a caller tell "mine"
    from "someone else's, merely detected by scanning the process table"
    apart, both for display (RunningNow.tsx's own account-attributed
    job_admission.py entry would otherwise duplicate this one) and for
    safety (Stop must not offer to kill a job this account never started).
    """
    snap = core.get_job(account_id).snapshot(since)
    external = False
    if not snap["running"]:
        ext = core._external_job_snapshot(since)
        if ext is not None:
            snap = ext
            external = True
    snap["external"] = external
    # AFTER the external scan, not before it. In a freshly restarted process
    # JOBS starts empty, so the in-memory Job has no name and this comparison
    # short-circuited on the empty string -- the ps scan then supplied the
    # real name a few lines later, and the caller got it under whatever name
    # it had asked for. Which is the same wrong answer, arrived at through
    # the fix meant to prevent it.
    #
    # `want` is the job the caller asked about. There is one Job per account
    # and it is reused, so once a run finishes and the next one starts, this
    # object carries the NEW job's name, lines and elapsed. A poller watching
    # "reset target" was handed a freshly-started "seed": same shape,
    # plausible numbers, wrong job. Live, that reported a completed
    # 298,185-item deletion as a job that had been destroyed.
    #
    # The finished run is not lost: Job.start writes its transcript to a file
    # and saves a result JSON on completion, precisely so it survives the
    # object being reused. So answer from there.
    if want and (snap.get("name") or "") != want:
        running_now = snap["name"] if snap.get("running") else None
        saved = core.load_job_result(account_id, want)
        if saved:
            saved = dict(saved)
            saved.update({"live": False, "running": False,
                          "requested": want, "now_running": running_now})
            return saved
        return {"name": want, "requested": want, "live": False,
                "running": False, "rc": None, "lines": [], "unknown": True,
                "now_running": running_now,
                "error": f"no job named {want!r} has run for this account"}
    return snap
