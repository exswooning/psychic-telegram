"""Helpers around the one-job-at-a-time Job class (moved out of webui.py by concern, 16 Dec 2026).

Functions only: classes and state stay in webui and every one of its names is reached through `core`, so a test
that monkeypatches webui still reaches them. Imported by webui where this section was."""
from __future__ import annotations

import account_context
import contextlib
import job_admission
import job_queue
import json
import os
import re
import time

import webui as core


def job_result_path(account_id: int | None, name: str) -> str:
    """One file per (account, job name) -- only the *last* completed run is
    kept, not a history. operator_actions_log already covers audit/history
    for gated actions; this is just "what did the thing I just ran actually
    do", which a restart must not be able to erase.
    """
    here = os.path.dirname(os.path.abspath(core.__file__))
    d = os.path.join(here, "logs", "jobs", "_none" if account_id is None else str(account_id))
    safe_name = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "job"
    return os.path.join(d, f"{safe_name}.json")


def job_log_path(account_id: int | None, name: str) -> str:
    """The live transcript of the CURRENT run, beside its saved result.

    Separate from job_result_path's .json (which is only written once the
    run finishes): this is the file the child process writes to directly
    while it runs, so it is readable by anything, at any time, including a
    freshly restarted server that never held this job in memory.
    """
    return core.job_result_path(account_id, name)[: -len(".json")] + ".log"


def start_run_log(account_id: int | None, name: str) -> str:
    """A file of its own for the run about to start; `job_log_path` then points at it.

    Until now every run appended to (or truncated) the one `<job>.log`, so a long job's log mixed
    several runs and a truncating launcher erased the last one. The run's file is
    `runs/<job>.<UTC time>.log` beside it, and `<job>.log` becomes a symlink to it: every reader
    that opens, stats or lists `<job>.log` is unchanged. A plain `<job>.log` from before per-run
    files is kept as `runs/<job>.<its mtime>.log`, not lost.
    """
    path = core.job_log_path(account_id, name)
    folder = os.path.dirname(path)
    runs = os.path.join(folder, "runs")
    os.makedirs(runs, exist_ok=True)
    stem = os.path.basename(path)[: -len(".log")]
    if os.path.isfile(path) and not os.path.islink(path):
        os.replace(path, os.path.join(runs, f"{stem}.{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(os.path.getmtime(path)))}.old.log"))
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    run, n = os.path.join(runs, f"{stem}.{stamp}.log"), 1
    while os.path.exists(run):          # two runs in one second
        n += 1
        run = os.path.join(runs, f"{stem}.{stamp}-{n}.log")
    tmp = f"{path}.{os.getpid()}.tmp"
    with contextlib.suppress(OSError):
        os.unlink(tmp)
    os.symlink(os.path.relpath(run, folder), tmp)
    os.replace(tmp, path)               # atomic: a reader sees the old run's file or the new one
    return run


def prune_job_archives(d: str, keep: int | None = None) -> None:
    """Drop the oldest archived runs past `keep`. Best-effort by design:
    losing history is not worth failing a job save over.

    The default is read here rather than bound to the signature, so
    changing ARCHIVE_KEEP actually changes what this keeps."""
    keep = core.ARCHIVE_KEEP if keep is None else keep
    try:
        arch = [f for f in os.listdir(d) if core.ARCHIVE_RE.match(f)]
    except OSError:
        return
    if len(arch) <= keep:
        return
    # By the timestamp in the name, not mtime -- a redeploy's rsync rewrites
    # mtimes and would otherwise make the whole history look equally new.
    arch.sort(key=lambda f: int(core.ARCHIVE_RE.match(f).group("ts")), reverse=True)
    for f in arch[keep:]:
        try:
            os.unlink(os.path.join(d, f))
        except OSError:
            pass


def completed_jobs(account_id: int | None) -> list[dict]:
    """Every completed run this account has a record of, newest first.

    Read off disk rather than from memory: a Job lives in this process only,
    so a restart -- i.e. every deploy -- loses the lot, and there have been
    several tonight. The transcripts survive precisely so the page does not
    have to.

    Summaries only. The lines are the large part and are fetched per job by
    the existing ?name= route when someone opens one.
    """
    out: list[dict] = []
    try:
        d = os.path.dirname(core.job_result_path(account_id, "x"))
        files = os.listdir(d)
    except OSError:
        return out

    def row(res: dict, stem: str, run_id: str | None) -> dict:
        return {
            # runId addresses ONE run; name addresses "the latest run called
            # this". Both are here because the archives only start at the
            # first save after this shipped -- everything older can still
            # only be fetched by name.
            "runId": run_id,
            "name": res.get("name") or stem.replace("_", " "),
            "rc": res.get("rc"),
            "started": res.get("started"),
            "finished": res.get("finished"),
            "elapsed": res.get("elapsed"),
            "lineCount": res.get("line_count") or len(res.get("lines") or []),
            "fromTranscript": bool(res.get("from_transcript")),
            # Whether the request behind this run was recorded. Runs from
            # before that shipped have none, and cannot be replayed.
            "retryable": bool(res.get("retry")),
        }

    archived: set[str] = set()
    for f in files:
        m = core.ARCHIVE_RE.match(f)
        if not m:
            continue
        try:
            with open(os.path.join(d, f), encoding="utf-8") as fh:
                res = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(res, dict):   # another tool's JSON in the jobs folder, not a run result
            continue
        archived.add(m.group("stem"))
        out.append(row(res, m.group("stem"), f[: -len(".json")]))

    # Runs that finished before archives existed, and transcripts whose save
    # never happened at all -- one row each, because one run is all they can
    # prove. Skipped where the same job has archives: its newest archive IS
    # this file, and listing both showed every job twice.
    #
    # Both extensions, not just .json. A .json is written by the in-memory
    # Job when a run finishes; a .log is written by the child itself, the
    # whole time. So any run the Job object never owned -- a process started
    # outside it, or one that outlived the restart that forgot it -- has a
    # complete transcript and no result file, and listing only .json made it
    # invisible. Live: a five-hour 200-user seed left 611 KB of seed.log and
    # no seed.json, and the page showed one unrelated wipe as the entire
    # history of the account.
    seen: set[str] = set()
    for f in files:
        if core.ARCHIVE_RE.match(f):
            continue
        if f.endswith(".json"):
            stem = f[: -len(".json")]
        elif f.endswith(".log"):
            stem = f[: -len(".log")]
        else:
            continue
        if stem in archived or stem in seen:
            continue
        seen.add(stem)
        res = (core.load_job_result(account_id, stem.replace("_", " "))
               or core.load_job_result(account_id, stem))
        if isinstance(res, dict) and res:   # e.g. form_deep_check_p56.json is a list, not a run (500'd the page)
            out.append(row(res, stem, None))
    out.sort(key=lambda j: j.get("finished") or 0, reverse=True)
    return out


def load_job_archive(account_id: int | None, run_id: str) -> dict | None:
    """One archived run by id. The id comes from completed_jobs and is
    checked against ARCHIVE_RE before it touches a path -- it arrives from a
    query string, and `../../etc/passwd` is a job name as far as this
    function knows."""
    if not core.ARCHIVE_RE.match(f"{run_id}.json"):
        return None
    d = os.path.dirname(core.job_result_path(account_id, "x"))
    try:
        with open(os.path.join(d, f"{run_id}.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None


def load_job_result(account_id: int | None, name: str) -> dict | None:
    path = core.job_result_path(account_id, name)
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        pass
    # The .json is written by the in-memory Job when the run finishes. The
    # .log is written by the child itself, line by line, the whole time --
    # which is why it survives things the .json does not: a restart, a Job
    # object reused by the next run, a save that never happened.
    #
    # Live, a reset that removed 240 drive roots and 298,185 mail items left
    # a complete transcript and an empty .json, so "has this job ever run"
    # answered no about a run whose own output was sitting on disk. Reading
    # the transcript is the difference between "no record" and "no record in
    # the place I looked first".
    log = core.job_log_path(account_id, name)
    # Only the tail is read. A migrate transcript on the live box is 77MB,
    # and every byte before the last few hundred lines is thrown away here
    # anyway -- reading the whole file to discard it stalls the request and
    # holds the lot in memory. The first line of the window is dropped
    # because seeking lands mid-line.
    tail = 256 * 1024
    try:
        size = os.path.getsize(log)
        with open(log, encoding="utf-8", errors="replace") as fh:
            if size > tail:
                fh.seek(size - tail)
                fh.readline()
            lines = [ln.rstrip("\n") for ln in fh]
    except OSError:
        return None
    if not lines:
        return None
    return {"name": name, "rc": None, "running": False,
            # The transcript records no finish time -- nothing wrote one.
            # The file's own mtime is the last moment the run printed
            # anything, which is the closest true answer available and puts
            # the row in the right place in a list sorted by when things
            # ended. Rows with no time at all all sorted to the bottom
            # together, oldest-looking first.
            "finished": os.path.getmtime(log),
            "lines": lines[-400:], "from_transcript": True,
            # "at least this many" once the file was truncated -- the count
            # must not claim to have seen a 77MB file it only read the end of.
            "line_count": len(lines), "truncated": size > tail}


def get_job(account_id: int | None) -> core.Job:
    """One Job instance per account, lazily created -- see the class
    docstring above for what a Job actually is. Only /api/seed,
    /api/reset_target, and the /api/job poller are account-scoped today;
    every other endpoint that launches or reads a Job (Setup Wizard,
    Deploy, stages/report payloads) still reads the plain `JOB` name below,
    which is simply JOBS[None] -- the legacy, single-tenant behaviour this
    had before per-account isolation existed, unchanged for account #1 and
    every caller with no account context to give."""
    if account_id not in core.JOBS:
        core.JOBS[account_id] = core.Job(account_id)
    return core.JOBS[account_id]


def queue_payload(account_id: int | None = None) -> dict:
    """What is running, what is waiting, and what the queue has done.

    Deliberately includes other accounts' rows as names-and-positions only:
    "you are third" is useless without being able to see that the two ahead
    of you are real, and the old 503 told a tenant nothing at all about why
    their launch was refused.
    """
    job_admission.reap_dead()
    active = [j for j in job_admission.list_active() if job_admission.is_live(j)]
    return {
        "capacity": job_admission.MAX_CONCURRENT_TENANT_JOBS,
        "running": [{"jobName": j.get("job_name"), "startedAt": j.get("started_at"),
                     "mine": j.get("account_id") == account_id}
                    for j in active],
        "waiting": [{"id": w["id"], "jobName": w["job_name"],
                     "requestedBy": w.get("requested_by") or "",
                     "queuedAt": w.get("queued_at"), "position": i + 1,
                     "mine": w.get("account_id") == account_id}
                    for i, w in enumerate(job_queue.waiting())],
        "recent": [{"id": r["id"], "jobName": r["job_name"], "status": r["status"],
                    "requestedBy": r.get("requested_by") or "",
                    "queuedAt": r.get("queued_at"),
                    "finishedAt": r.get("finished_at"),
                    "detail": r.get("detail") or "",
                    "mine": r.get("account_id") == account_id}
                   for r in job_queue.recent(15)],
    }


def _dms_metrics_payload(account_id: int | None = None) -> dict:
    """The last DMS counters scraped from the console for THIS account (dms_migrate.metrics_path), plus their
    age. A fixed file named by DMS_METRICS_FILE (tests, one-off use) still wins."""
    import dms_migrate
    path = os.getenv("DMS_METRICS_FILE") or (dms_migrate.metrics_path(account_id) if account_id is not None
                                             else core.DMS_METRICS_FILE)
    data, age = None, None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        read_at = data.get("read_at")
        if read_at:
            age = int(time.time()) - int(read_at)
    except (FileNotFoundError, ValueError):
        pass
    return {"data": data, "ageSeconds": age,
            "eta": dms_migrate.import_eta(
                os.path.splitext(path)[0] + ".history.jsonl",
                dms_migrate.source_mail_total(account_context.db_path(account_id)) if account_id is not None else 0)}


def get_parallel_job(account_id: int | None, name: str) -> core.Job:
    """A Job instance for an action that runs alongside the account's main
    migration (e.g. the DMS mail import). Keyed separately so it neither
    blocks nor is blocked by the primary Job, and so its output is its own."""
    key = (account_id, name)
    if key not in core._PARALLEL_JOBS:
        core._PARALLEL_JOBS[key] = core.Job(account_id)
    return core._PARALLEL_JOBS[key]
