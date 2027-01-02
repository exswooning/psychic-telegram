"""
run_watch.py -- notice what happened to a run, write it down, and hand a
problem to whoever can fix it.

"Keep an eye on the job" used to mean a person (or a Claude session) polling,
which stops the moment they close the window and leaves no record of what was
seen. This does it continuously, on the server, and keeps the answer.

How it works, and why it is built this way
------------------------------------------
It OBSERVES, it does not hook. Every heavy job -- a seed launched by webui.py, a
migration launched by api_server.py -- registers a row in the admission table
(job_admission), and that table is the one place both processes already write.
The watcher reads it: a process that appears is a run that started, one that
disappears is a run that finished. Observing means nothing in the launchers had
to change, so watching a seed needs no restart of the service running it.

State lives in the database (run_events), not in memory. A run is "open" while
it has a started event and no finished one, so a restart of the watcher finds
its open runs where it left them and notices any that ended in the meantime.

An exit code is recorded only where one was actually observed. A run whose exit
was not seen has rc NULL, and NULL is never treated as success: the report says
"exit unknown", and the benchmark for it comes back unknown.

What it raises an incident for
------------------------------
  crashed       a finished run with a non-zero exit (a signal death is negative)
  verdict_fail  a run that exited 0 but whose report failed a benchmark -- the
                quiet failure, which is the one nobody was watching for
  failing       a burst of new failures WHILE a migration runs, so a bad
                deploy or a quota wall is seen in minutes, not at the end
  stalled       the supervisor ended a wedged run
  traceback     a seed's log grew a Traceback

One problem recurring is one incident with a count (same fingerprint inside the
dedupe window), never a hundred rows. Each new incident gets a brief written
for whoever fixes it -- see write_brief -- and a line in a feed file that a
session can tail.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import control_plane_db as cpdb
import notify

log = logging.getLogger("run_watch")

HERE = os.path.dirname(os.path.abspath(__file__))
INCIDENT_DIR = os.path.join(HERE, "logs", "incidents")

DEDUPE_HOURS = 6
# New FAILED/BLOCKED rows between two looks that count as a burst. A handful of
# failures is normal on a real tenant; a run that starts failing dozens per
# minute is not.
BURST_MIN_FAILURES = 25
BURST_ERROR_FAILURES = 200
SEED_WARN_BURST = 15
# How long a run that vanished with no exit code waits for its launcher to record one.
RC_GRACE_SEC = 120

# A tally is deliberately absent: it measures the tenants for a report, it is not
# a run to be judged (it moves nothing, so it would score as "migrated nothing").
MIGRATION_JOBS = {"migrate": "migration", "delta": "migration"}
# A job that measures the tenants after the run: when it ends cleanly the latest migration's report is built
# again, so its fidelity benchmarks read the new numbers (19 Nov 2026: a whole-tenant tally left six of them UNKNOWN).
REGRADE_AFTER = {"user-tally", "tally", "dms"}


def regrade_last_migration(aid, make_report, only_unverified: bool = False) -> None:
    """A run's report is built when it exits, before its per-user tally follow-on has
    counted anything, so it reads UNVERIFIED. When that tally finishes, the latest
    migration's report is built again -- now graded against the users it ran
    (run_report._run_users_fidelity) -- and replaces the ungraded one. After the parity
    gate records, only a report still UNVERIFIED is built again (graded by the gate:
    run_report._gate_fidelity), so every check does not rebuild a graded one (lesson 141)."""
    last = next((r for r in list_runs(aid, limit=5000)
                 if r["jobName"] in MIGRATION_JOBS and r.get("finishedAt")), None)
    if not last:
        return
    if only_unverified:
        import run_report
        newest = next((r for r in run_report.list_reports(aid) if r.get("kind") == "migration"), None)
        if not newest or newest.get("verdict") != "UNVERIFIED":
            return
    run = {"returnCode": last["rc"], "startedAt": last["startedAt"],
           "finishedAt": last["finishedAt"], "name": last["jobName"]}
    try:
        make_report(aid, last["jobName"], "migration", run)
    except Exception as exc:      # noqa: BLE001 - the earlier report stands
        log.warning("regrading the report after the tally failed: %s", exc)


def report_kind(job_name: str) -> str | None:
    """Which kind of report a finished job earns, or None for jobs (setup,
    reset, provisioning) that have no report."""
    if (job_name or "").startswith("seed"):
        return "seed"
    return MIGRATION_JOBS.get(job_name)


def _now_iso(dt: datetime | None = None) -> str:
    return (dt or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _epoch(iso: str | None) -> float | None:
    try:
        d = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------
def chosen_users(argv) -> list[str]:
    """The users a run was started for (`--user X` / `--user=X`), or [] for a whole-tenant run."""
    if isinstance(argv, str):
        try:
            argv = json.loads(argv)
        except ValueError:
            return []
    argv = list(argv or [])
    out = [argv[i + 1] for i, a in enumerate(argv) if a == "--user" and i + 1 < len(argv)]
    return out + [a.partition("=")[2] for a in argv if str(a).startswith("--user=")]


WINDOWED = {"gmail", "calendar"}      # what a Delta's --days decides; Drive, contacts and tasks compare everything


def partial_services(argv) -> list[str]:
    """The run's services when they leave mail or calendar out, else []."""
    if isinstance(argv, str):
        try:
            argv = json.loads(argv)
        except ValueError:
            return []
    argv = list(argv or [])
    said = [argv[i + 1] for i, a in enumerate(argv) if a == "--services" and i + 1 < len(argv)]
    names = {s.strip().lower() for s in ",".join(said).split(",") if s.strip()}
    return [] if not names or "all" in names or WINDOWED <= names else sorted(names)


def last_full_run(account_id) -> datetime | None:
    """Everybody's mail and calendar have been read up to here: the START of the newest Delta of everyone that exited 0. Before
    there is one, of the first migrate run of any kind: a later one skips whoever is finished, so it says nothing about
    them (lesson 228). None when none is recorded."""
    with cpdb.ro() as c:
        rows = c.execute(
            "SELECT s.detail, COALESCE(s.started_at, s.at) began FROM run_events s WHERE s.event='started' "
            "AND s.account_id=? AND s.job_name='delta' AND 0=(SELECT f.rc FROM run_events f "
            "WHERE f.event='finished' AND f.job_name=s.job_name AND f.account_id=s.account_id "
            "AND COALESCE(f.pid,-1)=COALESCE(s.pid,-1) AND f.id>s.id ORDER BY f.id LIMIT 1) ORDER BY s.id DESC",
            (account_id,)).fetchall()
        first = c.execute("SELECT COALESCE(started_at, at) FROM run_events WHERE event='started' AND account_id=? "
                          "AND job_name='migrate' ORDER BY id LIMIT 1", (account_id,)).fetchone()
    for r in rows:
        try:
            scope = json.loads(r["detail"]) if r["detail"] else {}
        except ValueError:
            scope = {}
        if not (isinstance(scope, dict) and (scope.get("users") or scope.get("services"))):
            return datetime.fromtimestamp(_epoch(r["began"]), timezone.utc)
    return datetime.fromtimestamp(_epoch(first[0]), timezone.utc) if first else None


def record_started(account_id, job_name: str, pid=None, started_at=None, users=None, services=None) -> None:
    with cpdb.rw() as c:
        _note_start(c, account_id, job_name, pid, started_at, users, services)


def _note_start(c, account_id, job_name: str, pid, started_at, users, services) -> None:
    # The run's chosen users ride on its started row, so its report judges those users, not the whole ledger
    # (VM, 29 Nov 2026: every one-user scenario run read "users_failed 13%" from earlier runs' rows).
    # Its services too when it left mail or calendar out: such a run moves no look-back (last_full_run).
    scope = {k: v for k, v in (("users", users), ("services", services)) if v}
    detail = json.dumps(scope) if scope else ""
    c.execute("INSERT INTO run_events(account_id, job_name, event, pid, started_at, detail) "
              "VALUES(?,?,?,?,?,?)", (account_id, job_name, "started", pid, started_at, detail))


def users_of_run(account_id, job_name: str, pid) -> list[str]:
    """The chosen users recorded when this run started, or [] (whole tenant, or not known)."""
    with cpdb.ro() as c:
        r = c.execute("SELECT detail FROM run_events WHERE event='started' AND job_name=? AND "
                      "COALESCE(account_id,-1)=COALESCE(?,-1) AND COALESCE(pid,-1)=COALESCE(?,-1) "
                      "ORDER BY id DESC LIMIT 1", (job_name, account_id, pid)).fetchone()
    try:
        return list((json.loads(r["detail"]) or {}).get("users") or []) if r and r["detail"] else []
    except (ValueError, AttributeError):
        return []


def record_finished(account_id, job_name: str, rc, pid=None, started_at=None, detail: str = "", argv=None) -> None:
    """One finished event per run. A second call for the same run (the launcher
    saw the exit and so did the observer) is ignored rather than doubled -- and
    the first one wins, which is the launcher's, because it holds the real exit
    code and the observer only knows the process is gone.

    `argv`: the launcher's command line. A run that was over before the observer's first look had no start on record, and what
    goes by starts never saw it: the last catch-up of a small Workspace read "has not started" (lesson 285)."""
    same = "job_name=? AND COALESCE(account_id,-1)=COALESCE(?,-1) AND COALESCE(pid,-1)=COALESCE(?,-1)"
    key = (job_name, account_id, pid)
    with cpdb.rw() as c:
        start = c.execute(f"SELECT MAX(id) m FROM run_events WHERE event='started' AND {same}", key).fetchone()["m"]
        if start is not None and c.execute(
                f"SELECT 1 FROM run_events WHERE event='finished' AND {same} AND id > ?",
                (*key, start)).fetchone():
            return
        if start is None and argv is not None:
            _note_start(c, account_id, job_name, pid, started_at, chosen_users(argv), partial_services(argv))
        c.execute("INSERT INTO run_events(account_id, job_name, event, pid, rc, started_at, detail) "
                  "VALUES(?,?,?,?,?,?,?)", (account_id, job_name, "finished", pid, rc, started_at, detail))


def open_runs() -> list[dict]:
    """Runs that started and have not been seen to finish."""
    with cpdb.ro() as c:
        rows = c.execute(
            "SELECT s.* FROM run_events s WHERE s.event='started' AND NOT EXISTS ("
            " SELECT 1 FROM run_events f WHERE f.event='finished' AND f.job_name=s.job_name"
            " AND COALESCE(f.account_id,-1)=COALESCE(s.account_id,-1)"
            " AND COALESCE(f.pid,-1)=COALESCE(s.pid,-1) AND f.id > s.id)").fetchall()
    return [dict(r) for r in rows]


def unhandled_finished() -> list[dict]:
    with cpdb.ro() as c:
        rows = c.execute("SELECT * FROM run_events WHERE event='finished' AND handled_at IS NULL "
                         "ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def mark_handled(event_id: int) -> None:
    with cpdb.rw() as c:
        c.execute("UPDATE run_events SET handled_at=? WHERE id=?", (_now_iso(), event_id))


def list_runs(account_id, limit: int | None = 200, skip: tuple = ()) -> list[dict]:
    """Every run this account has had, newest first, `skip`ped kinds aside -- for a History page, not for
    anything that decides an incident (open_runs/unhandled_finished above still own
    that). Paired the same way a finished event is matched to its own started one
    elsewhere in this module: same (job_name, pid), oldest unmatched started row
    first -- a pid can only have one run open at a time, so the events nest in
    order. A started row with no finished match yet is included as still running,
    whether that is genuinely true or this watcher's own process was restarted
    mid-run and never saw the exit (see reap_dead's docstring in job_admission.py
    for the same situation from the admission table's side).
    """
    with cpdb.ro() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT id, at, job_name, event, pid, rc, started_at, detail FROM run_events "
            "WHERE COALESCE(account_id,-1)=COALESCE(?,-1) ORDER BY id", (account_id,)).fetchall()]
    open_by_key: dict[tuple, list[dict]] = {}
    runs: list[dict] = []
    for r in rows:
        if r["job_name"] in skip:
            continue
        key = (r["job_name"], r["pid"])
        if r["event"] == "started":
            open_by_key.setdefault(key, []).append(r)
            continue
        pending = open_by_key.get(key)
        started = pending.pop(0) if pending else None
        runs.append({
            "jobName": r["job_name"], "pid": r["pid"],
            "startedAt": (started or {}).get("started_at") or (started or {}).get("at") or r["started_at"],
            "finishedAt": r["at"], "rc": r["rc"], "detail": r["detail"], "running": False,
        })
    for pending in open_by_key.values():
        for started in pending:
            runs.append({
                "jobName": started["job_name"], "pid": started["pid"],
                "startedAt": started["started_at"] or started["at"],
                "finishedAt": None, "rc": None, "detail": "", "running": True,
            })
    runs.sort(key=lambda run: started if (started := _epoch(run["startedAt"])) is not None
              else float("-inf"), reverse=True)
    return runs[:limit]


# What a catch-up or a mirror runs, time after time.
REPEATING = ("delta", "dms", "verify", "mirror")


def fold_repeats(runs: list[dict]) -> list[dict]:
    """Runs of a kind in REPEATING that ended clean, one after another, as one row: the newest, with how many (`times`)
    and when the first of them began (`since`). Any other run between two of them keeps them apart. `runs` newest first.
    At one catch-up every half hour they filled the History's latest 200 within two days (lesson 215)."""
    out, newest = [], {}
    for r in runs:
        name = r["jobName"]
        if name not in REPEATING or r["rc"] != 0:
            newest = {}
        elif name in newest:
            newest[name].update(times=newest[name].get("times", 1) + 1, since=r["startedAt"])
            continue
        else:
            newest[name] = r
        out.append(r)
    return out


def _scheduled_catch_up(aid, name: str) -> bool:
    """A Delta of a client with a catch-up schedule: up to 48 a day, so a clean one is no news (lesson 215)."""
    if name != "delta" or aid is None:
        return False
    import catch_up
    return bool(catch_up.state(aid).get("everyHours"))


# ---------------------------------------------------------------------------
# Incidents
# ---------------------------------------------------------------------------
def feed_path() -> str:
    return os.path.join(INCIDENT_DIR, "feed.log")


def _feed(line: str) -> None:
    try:
        os.makedirs(INCIDENT_DIR, exist_ok=True)
        with open(feed_path(), "a", encoding="utf-8") as fh:
            fh.write(f"{_now_iso()} {line}\n")
    except OSError as exc:      # noqa: BLE001 - a feed that cannot be written is not worth a crash
        log.warning("incident feed unwritable: %s", exc)


def normalise(msg: str) -> str:
    """A failure message with the parts that vary stripped, so the same problem
    on different users or ids has one fingerprint."""
    # Drive and Gmail ids are long base64-ish tokens, not hex.
    m = re.sub(r"\b[\w-]{20,}\b", "<id>", msg or "")
    m = re.sub(r"[\w.+-]+@[\w.-]+", "<user>", m)
    m = re.sub(r"\d+", "N", m)
    return m[:80]


def open_incident(*, kind: str, title: str, summary: str, account_id, job_name: str,
                  fingerprint: str, severity: str = "error", run_id: str | None = None,
                  brief_text: str | None = None) -> tuple[int, bool]:
    """Open an incident, or bump the open one with the same fingerprint.
    Returns (id, is_new). Only a NEW incident writes a brief and notifies."""
    cutoff = _now_iso(datetime.now(timezone.utc) - timedelta(hours=DEDUPE_HOURS))
    with cpdb.rw() as c:
        c.execute("BEGIN IMMEDIATE")      # two threads that say it in the same instant each found none open: two notices
        # Written for a person, it is the same one until it is closed: a day later a second one stood beside it (lesson 316).
        row = c.execute("SELECT id, severity FROM incidents WHERE fingerprint=? AND status IN "
                        "('open','acknowledged') AND (last_seen_at >= ? OR kind='domain_rename') ORDER BY id DESC LIMIT 1",
                        (fingerprint, cutoff)).fetchone()
        if row:
            worse = severity == "error" and row["severity"] != "error"
            c.execute("UPDATE incidents SET occurrences=occurrences+1, last_seen_at=?, title=?, summary=?,"
                      " severity=CASE WHEN ? THEN 'error' ELSE severity END WHERE id=?",
                      (_now_iso(), title, summary, 1 if worse else 0, row["id"]))
            return row["id"], False
        cur = c.execute("INSERT INTO incidents(account_id, job_name, kind, severity, fingerprint,"
                        " title, summary, run_id) VALUES(?,?,?,?,?,?,?,?)",
                        (account_id, job_name, kind, severity, fingerprint, title, summary, run_id))
        inc_id = cur.lastrowid
    brief_path = None
    text = brief_text or f"# Incident {inc_id}: {title}\n\n{summary}\n"
    try:
        os.makedirs(INCIDENT_DIR, exist_ok=True)
        brief_path = os.path.join(INCIDENT_DIR, f"{inc_id}.md")
        with open(brief_path, "w", encoding="utf-8") as fh:
            fh.write(text)
        with cpdb.rw() as c:
            c.execute("UPDATE incidents SET brief_path=? WHERE id=?", (brief_path, inc_id))
    except OSError as exc:      # noqa: BLE001 - the incident stands without its file
        log.warning("brief unwritable for incident %s: %s", inc_id, exc)
    _feed(f"INCIDENT #{inc_id} {severity} {kind} account={account_id} job={job_name} :: {title}"
          f" -> brief: {brief_path or '(unwritable)'}")
    try:
        notify.send(f"[{severity}] {title}", f"{summary[:400]}\nIncident #{inc_id}", severity,
                    issue_body=text)
    except Exception as exc:      # noqa: BLE001 - never let a notification break the watcher
        log.warning("notify failed: %s", exc)
    return inc_id, True


def list_incidents(status: str | None = None, account_id=None, limit: int | None = 100) -> list[dict]:
    """Newest first. limit=None reads them all: a sweep or gate that decides on the list must see every one
    (lesson 118: the newest 100 or 500 left older incidents unclosed and a not-ready tenant unseen)."""
    q, args = "SELECT * FROM incidents", []
    where = []
    if status:
        where.append("status=?"); args.append(status)
    if account_id is not None:
        where.append("account_id=?"); args.append(account_id)
    if where:
        q += " WHERE " + " AND ".join(where)
    q += " ORDER BY last_seen_at DESC"
    if limit is not None:
        q += " LIMIT ?"
        args.append(limit)
    with cpdb.ro() as c:
        return [dict(r) for r in c.execute(q, args).fetchall()]


def get_incident(incident_id: int) -> dict | None:
    with cpdb.ro() as c:
        row = c.execute("SELECT * FROM incidents WHERE id=?", (incident_id,)).fetchone()
    return dict(row) if row else None


def set_status(incident_id: int, status: str, note: str = "") -> bool:
    if status not in ("open", "acknowledged", "resolved"):
        raise ValueError(f"bad status {status!r}")
    with cpdb.rw() as c:
        cur = c.execute("UPDATE incidents SET status=?, note=CASE WHEN ?='' THEN note ELSE ? END,"
                        " resolved_at=CASE WHEN ?='resolved' THEN ? ELSE NULL END WHERE id=?",
                        (status, note, note, status, _now_iso(), incident_id))
        return cur.rowcount > 0


def close_account(account_id: int, note: str) -> int:
    """Resolve every open or acknowledged incident of one client: its migration was approved as finished."""
    with cpdb.rw() as c:
        return c.execute("UPDATE incidents SET status='resolved', note=?, resolved_at=? WHERE account_id=? "
                         "AND status IN ('open','acknowledged')", (note, _now_iso(), account_id)).rowcount


STOP_ACTIONS = ("job.stop", "job.force-stop", "stop job", "stop job (force)", "source-guard.auto-stop",
                "domain-rename.stop", "cap-schedule.stop", "cap-schedule.force-stop", "source-guard.kill")


def stopped_by(pid, since: str | None) -> str | None:
    """Who asked this run to stop, if a person did: an audited Stop from either server
    that names its pid, since it started. A run killed after one is stopped, not crashed."""
    if not pid:
        return None
    with cpdb.ro() as c:
        rows = c.execute("SELECT actor, target, detail, params_json FROM operator_actions_log "
                         f"WHERE action IN ({','.join('?' * len(STOP_ACTIONS))}) AND started_at >= ? "
                         "ORDER BY id DESC", (*STOP_ACTIONS, since or "")).fetchall()
    named = re.compile(rf"(?<!\d){int(pid)}(?!\d)")
    for r in rows:
        if any(named.search(str(r[k] or "")) for k in ("target", "detail", "params_json")):
            return r["actor"] or "a person"
    return None


def _run_started(ev: dict) -> str | None:
    if ev.get("started_at"):
        return ev["started_at"]
    with cpdb.ro() as c:
        r = c.execute("SELECT at FROM run_events WHERE event='started' AND job_name=? AND "
                      "COALESCE(account_id,-1)=COALESCE(?,-1) AND COALESCE(pid,-1)=COALESCE(?,-1) "
                      "AND id < ? ORDER BY id DESC LIMIT 1",
                      (ev["job_name"], ev["account_id"], ev.get("pid"), ev["id"])).fetchone()
    return r["at"] if r else None


NO_START = {"delta": "A catch-up could not start", "migrate": "The migration could not start"}      # refused before it began


def not_ready(rc, lines) -> str:
    """Why a run never began: readiness.gate's own words, "" when it ended for another reason."""
    return next((t[len("NOT READY: "):].strip() for t in reversed(lines or []) if t.startswith("NOT READY: ")), "") if rc == 2 else ""


def waiting_for_a_person(account_id) -> list[dict]:
    """The open problems that are written for whoever runs the migration, and that only they can end: Home names them under
    "Needs you". The others are the job monitor's, and a domain switch has its own list (cutover.py). A run that was refused
    before it began is among them, since nothing goes on until a person acts, unless the sign-ins' own notice says why."""
    theirs = {f"domain-rename:{account_id}:{step}" for step in ("left", "joined", "licences", "services")}
    found = [i for st in ("open", "acknowledged") for i in list_incidents(st, account_id=account_id, limit=None)
             if i["kind"] == "watch_signins" or i.get("fingerprint") in theirs or i["title"] in NO_START.values()]
    said = any(i.get("fingerprint") == f"oversight:watch_signins:{account_id}:nobody" for i in found)
    return [i for i in found if not (said and i["title"] in NO_START.values())]


# ---------------------------------------------------------------------------
# Closing what has cleared
# ---------------------------------------------------------------------------
SWEEP_SEC = 60
# A later run of the same job exiting 0 says the process no longer crashes, stalls or
# throws. (A seed's warning burst is the same: its log is all there is to go on.) Its follow-ons start with it, so
# those an earlier run left out are owed no more (lesson 220).
_CLEARED_BY_A_CLEAN_RUN = {"crashed", "stalled", "traceback", "follow_on_skipped"}


def resolve(incident_id: int, reason: str) -> None:
    """Close an incident whose condition has cleared, and say what cleared it."""
    with cpdb.rw() as c:
        c.execute("UPDATE incidents SET status='resolved', resolved_at=?, note=? WHERE id=? "
                  "AND status IN ('open','acknowledged')",
                  (_now_iso(), f"closed on its own: {reason}", incident_id))
    _feed(f"RESOLVED #{incident_id} automatically :: {reason}")


def _later_run(inc: dict, event: str, clean: bool) -> str | None:
    with cpdb.ro() as c:
        r = c.execute(
            "SELECT at FROM run_events WHERE event=? AND job_name=? AND "
            "COALESCE(account_id,-1)=COALESCE(?,-1) AND at > ?" + (" AND rc=0" if clean else "")
            + " ORDER BY id LIMIT 1",
            (event, inc["job_name"], inc["account_id"], inc["last_seen_at"])).fetchone()
    return r["at"] if r else None


DMS_SETTLE_SEC = 1800


def _dms_under_way(inc: dict) -> str | None:
    """The DMS is really going, not merely launched: it finished cleanly, it is still running half an hour on,
    or a person stopped it (a decision). One stopped a minute after launch, while it was still signing in,
    closed this as "started" and so the hourly retry never asked again (account 3, 8 Nov 2026). A run that
    died on its own leaves it open, and the retry asks again."""
    with cpdb.ro() as c:
        start = c.execute("SELECT at, pid FROM run_events WHERE event='started' AND job_name=? AND "
                          "COALESCE(account_id,-1)=COALESCE(?,-1) AND at > ? ORDER BY id DESC LIMIT 1",
                          (inc["job_name"], inc["account_id"], inc["last_seen_at"])).fetchone()
        if not start:
            return None
        end = c.execute("SELECT at, rc FROM run_events WHERE event='finished' AND job_name=? AND "
                        "COALESCE(account_id,-1)=COALESCE(?,-1) AND COALESCE(pid,-1)=COALESCE(?,-1) AND at >= ? "
                        "ORDER BY id LIMIT 1", (inc["job_name"], inc["account_id"], start["pid"], start["at"])).fetchone()
    if end is None:
        began = _epoch(start["at"])
        return (f"the DMS has been running since {start['at']}"
                if began and time.time() - began >= DMS_SETTLE_SEC else None)
    if end["rc"] == 0:
        return f"the DMS ran and finished at {end['at']}"
    who = stopped_by(start["pid"], start["at"])
    return f"the DMS started at {start['at']} was stopped by {who}" if who else None


def _cleared(inc: dict, ledger_path_for) -> str | None:
    """Why this incident's condition no longer holds, or None while it still does.
    Only evidence closes one: a later run, the ledger, the mirror's or lifecycle's own
    state -- never the passage of time."""
    kind, job, aid = inc["kind"], inc["job_name"] or "", inc["account_id"]
    seed_burst = kind == "failing" and job.startswith("seed")
    if kind in _CLEARED_BY_A_CLEAN_RUN or seed_burst:
        at = _later_run(inc, "finished", clean=True)
        if at:
            return f"a later `{job}` run exited 0 at {at}"
        if kind == "crashed" and job == "dms":
            path = ledger_path_for(aid)
            return _dms_exit_cleared(inc, path) if path and os.path.isfile(path) else None
        return None
    if kind == "verdict_fail":
        # Cleared when a later report passes the very checks this one failed. Not
        # "a PASS": a run without a fresh tally is UNVERIFIED, never PASS, so that
        # rule would have held every benchmark incident open for good.
        import run_report
        failed = set(filter(None, inc["fingerprint"].rsplit(":", 1)[-1].split(",")))
        since = _epoch(inc["last_seen_at"]) or 0
        for rep in run_report.list_reports(aid):
            if rep.get("kind") != report_kind(job) or (_epoch(rep.get("generatedAt")) or 0) <= since:
                continue
            if rep.get("verdict") == "PASS":
                return f"a later report ({rep['id']}) passed its benchmarks"
            results = ((run_report.load_report(aid, rep["id"]) or {}).get("benchmarks") or {}).get("results", [])
            status = {r["id"]: r["status"] for r in results}
            if failed and all(status.get(f) == "pass" for f in failed):
                return f"a later report ({rep['id']}) passes {', '.join(sorted(failed))}"
        return None
    if kind == "dms_not_started":
        return _dms_under_way(inc)
    if kind == "teardown":
        import lifecycle
        st = lifecycle.state(aid) if aid is not None else {}
        if st.get("torn_down_at"):
            return f"teardown completed at {st['torn_down_at']}"
        return None if st.get("approved_at") else "the approval was undone"
    if kind == "disk_full":
        import housekeeping
        from config import Settings
        pct = housekeeping.worst_disk(Settings().scratch_dir)["pct"]
        return None if pct >= housekeeping.WARN_AT_PCT else f"the disk is {pct}% full again, under {housekeeping.WARN_AT_PCT}%"
    path = ledger_path_for(aid)
    if not path or not os.path.isfile(path):
        return None
    if kind == "source_unreadable":
        import lifecycle
        if lifecycle.state(aid).get("approved_at"):
            return "the migration was approved: nothing is owed from that source"
        with cpdb.ro(path) as c:
            last = c.execute("SELECT checked_at, report FROM source_guard_checks ORDER BY id DESC LIMIT 1").fetchone()
        if last and last["checked_at"] > inc["last_seen_at"] and not json.loads(last["report"] or "{}").get("sourceUnreadable"):
            return f"the source guard read the source again at {last['checked_at']}"
        return None
    if kind == "source_changed" and str(inc["fingerprint"] or "").startswith("source-guard"):
        with cpdb.ro(path) as c:
            last = c.execute("SELECT checked_at, verdict FROM source_guard_checks ORDER BY id DESC LIMIT 1").fetchone()
        if last and last["verdict"] == "CLEAN" and last["checked_at"] > inc["last_seen_at"]:
            return f"the source guard's check at {last['checked_at']} found the source clean"
    if kind == "dms_user_held":
        # The hold was a reason not to hand this mailbox to the DMS yet. Cleared once the DMS has delivered it: its newest
        # count verdict, taken after the hold, is fine.
        # One incident per DMS decision lists them all on its summary's first line (dms_pipeline.HELD_PREFIX); an older
        # one names its single user in the title.
        from mail_completion import OK_VERDICTS
        first = (inc["summary"] or "").split("\n", 1)[0]
        users = ([u.strip().lower() for u in first[len("held users: "):].split(",") if u.strip()]
                 if first.startswith("held users: ") else [(inc["title"] or "").split(" ", 1)[0].lower()])
        verdicts = _latest_mail_verdicts(path)
        waiting = [u for u in users if not (verdicts.get(u) and verdicts[u][1] in OK_VERDICTS
                                            and verdicts[u][0] > inc["last_seen_at"])]
        if users and not waiting:
            return (f"the DMS delivered {users[0]}'s mailbox" if len(users) == 1
                    else f"the DMS delivered all {len(users)} held mailboxes")
        return None
    if kind in ("failing", "pass_unexplained"):
        # failing:{account}:{job}:{normalised message}, from _watch_migration;
        # pass_unexplained:{services}:{normalised message}, from pass_retry
        family = inc["fingerprint"].split(":", 3 if kind == "failing" else 2)[-1]
        with cpdb.ro(path) as c:
            for r in c.execute("SELECT DISTINCT substr(COALESCE(error_message,'(no message)'),1,160) m "
                               "FROM audit_log WHERE status IN ('FAILED','BLOCKED')"):
                if normalise(r["m"]) == family:
                    return None
        return "none of these failures is left in the ledger"
    if kind == "pass_retry_stalled":
        # pass_retry_stalled:{services}, from pass_retry: every kind it had gone on trying
        import pass_retry
        with cpdb.ro(path) as c:
            who = [r[0] for r in c.execute("SELECT DISTINCT source_user FROM audit_log WHERE status='FAILED'")]
            left = pass_retry.failures(SimpleNamespace(conn=c), who, inc["fingerprint"].split(":", 1)[1].split(","))
        return None if left["transient"] or left["quota"] else "none of these failures is left in the ledger"
    if kind == "mirror_deletions_held":
        with cpdb.ro(path) as c:
            n = c.execute("SELECT COUNT(*) n FROM mirror_deletions WHERE status='awaiting'").fetchone()["n"]
        return None if n else "no deletion is waiting for a decision"
    if kind == "mirror_lag":
        import mirror_scheduler as ms
        s = ms.get_settings(aid)
        if not s["enabled"]:
            return "the mirror was switched off"
        since = ms.lag_since(s, ms.last_cycles(path))
        if since is not None and time.time() - since <= ms.LAG_INTERVALS * s["interval_min"] * 60:
            return "a good mirror cycle finished within the lag window"
    if kind == "mirror_failing":
        import mirror_scheduler as ms
        if not ms.get_settings(aid)["enabled"]:
            return "the mirror was switched off"
        recent = ms.last_cycles(path).get("recent_errors") or []
        if recent and not recent[0]:
            return "a mirror cycle finished without errors"
    return None


# One recurring condition raises a new incident each time it is seen again (a gate that fails every night, a run stopped at
# the daily limit every morning). The newest one stands for it; the older are history, not open problems.
_SUPERSEDABLE = frozenset({"parity_gate", "dms_user_held", "crashed", "failing", "pass_unexplained"})


def _latest_mail_verdicts(path: str) -> dict[str, tuple[str, str]]:
    """Each mailbox's newest count verdict across every count check in the ledger: {source: (checked_at, verdict)}."""
    out: dict[str, tuple[str, str]] = {}
    try:
        with cpdb.ro(path) as c:
            rows = c.execute("SELECT checked_at, report FROM mail_count_checks ORDER BY checked_at DESC").fetchall()
    except Exception:      # noqa: BLE001 - no count check yet: nothing to prove with
        return out
    for r in rows:
        try:
            for u in json.loads(r["report"]).get("users") or []:
                out.setdefault((u.get("source") or "").lower(), (r["checked_at"], u.get("verdict") or ""))
        except (ValueError, TypeError, AttributeError):
            continue
    out.pop("", None)
    return out


def _dms_exit_cleared(inc: dict, path: str) -> str | None:
    """A DMS job that exited 2 because its count check blocked some mailboxes. Cleared when every mailbox that check blocked
    now has a newer count verdict that is fine -- the job itself is not re-run just to prove it."""
    from mail_completion import OK_VERDICTS
    with cpdb.ro(path) as c:
        try:
            row = c.execute("SELECT checked_at, report FROM mail_count_checks WHERE checked_at <= ? "
                            "ORDER BY checked_at DESC LIMIT 1", (inc["last_seen_at"],)).fetchone()
        except Exception:      # noqa: BLE001
            return None
    if not row:
        return None
    try:
        blocked = [u["source"].lower() for u in json.loads(row["report"]).get("users") or []
                   if u.get("verdict") not in OK_VERDICTS and u.get("source")]
    except (ValueError, TypeError, AttributeError, KeyError):
        return None
    if not blocked:
        return None            # it exited 2 for some other reason: nothing here proves that is fixed
    now = _latest_mail_verdicts(path)
    for u in blocked:
        got = now.get(u)
        if not got or got[1] not in OK_VERDICTS or got[0] <= row["checked_at"]:
            return None
    return f"the {len(blocked)} mailbox(es) its count check blocked now count fine (checked after {row['checked_at']})"


def sweep_cleared(ledger_path_for) -> list[tuple[int, str]]:
    """Close every open or acknowledged incident whose condition has cleared."""
    closed = []
    live = list_incidents("open", limit=None) + list_incidents("acknowledged", limit=None)
    newest: dict[tuple, int] = {}
    for inc in live:
        if inc["kind"] in _SUPERSEDABLE and inc.get("fingerprint"):
            key = (inc["kind"], inc["fingerprint"])
            newest[key] = max(newest.get(key, 0), inc["id"])
    for inc in live:
        try:
            if inc["kind"] in _SUPERSEDABLE and inc.get("fingerprint") and inc["id"] < newest[(inc["kind"], inc["fingerprint"])]:
                why = f"superseded: #{newest[(inc['kind'], inc['fingerprint'])]} tracks the same condition"
            else:
                why = _cleared(inc, ledger_path_for)
        except Exception as exc:      # noqa: BLE001 - one unreadable condition must not stop the rest
            log.warning("could not check whether incident %s cleared: %s", inc["id"], exc)
            continue
        if why:
            resolve(inc["id"], why)
            closed.append((inc["id"], why))
    return closed


def read_brief(incident_id: int) -> str | None:
    inc = get_incident(incident_id)
    if not inc or not inc.get("brief_path"):
        return None
    try:
        with open(inc["brief_path"], encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None


# ---------------------------------------------------------------------------
# The hand-off
# ---------------------------------------------------------------------------
CLAUDE_STEPS = """\
## For whoever fixes this (written for Claude Code)

1. Read `CLAUDE.md` first: it explains the two Python versions in play, why
   deploys are dangerous mid-run, and what not to touch.
2. Reproduce before changing anything. The failure families above quote real
   messages; `tests/fakes.py` can usually recreate the shape without touching a
   live tenant. Write the failing test first.
3. Fix at the root, run the affected tests and then the suite, and syntax-check
   under the server's Python (3.10), which is older than a laptop's.
4. **Do not deploy without asking the operator.** A deploy restarts services and
   can kill a running seed or migration. If a run is in flight, say so and let
   them choose the moment.
5. When done: `python incidents.py resolve <id> --note "<what you changed>"`,
   and regenerate the report from the Final Report tab so it reflects the fix.
"""


def write_brief(*, incident_id: int | None, title: str, summary: str, account_id, job_name: str,
                kind: str, severity: str, report: dict | None, transcript: list[str] | None,
                rc=None) -> str:
    """The document an incident is handed over with: enough to start work
    without going back to the server to ask what happened."""
    lines = [f"# Incident{f' {incident_id}' if incident_id else ''}: {title}", "",
             f"- severity: **{severity}**   kind: `{kind}`", f"- account: {account_id}   job: `{job_name}`"
             + (f"   exit code: `{rc}`" if rc is not None else "   exit code: not observed"),
             f"- raised: {_now_iso()}", "", "## What happened", "", summary, ""]
    if report:
        f = report.get("facts") or {}
        b = report.get("benchmarks") or {}
        lines += ["## The run's report", "",
                  f"- report id: `{report.get('id')}`  (PDFs for a person and for Claude are on the "
                  "Final Report tab; JSON at `/api/v2/reports/<id>`)",
                  f"- verdict: **{report.get('verdict')}**  ({b.get('counts')})", ""]
        bad = [r for r in b.get("results", []) if r["status"] in ("fail", "warn")]
        if bad:
            lines += ["### Benchmarks not passing", ""]
            lines += [f"- **{r['status'].upper()}** `{r['id']}`: {r['display']}  (need {r['threshold']}; "
                      f"read from `{r['metric']}`)" for r in bad]
            lines.append("")
        steps = report.get("nextSteps") or []
        if steps:
            # The report already says what to do about what it found (for a refused
            # fill: the pool ran out, free space, run it again). Whoever picks this
            # up should not have to rediscover that from the log.
            lines += ["### What the report suggests", ""]
            lines += [f"- {t}" for t in steps[:6]]
            lines.append("")
        fam = f.get("failures") or []
        if fam:
            lines += ["### Failure families", ""]
            lines += [f"- {x['count']:,} x `{x['itemType']}`, {x['users']:,} user(s): {x['message']}"
                      for x in fam[:10]]
            lines.append("")
        sus = report.get("suspected") or []
        if sus:
            lines += ["### Where to look first (pattern match, not a diagnosis)", ""]
            lines += [f"- {s['where']} ({s['failures']:,} failures)" for s in sus[:6]]
            lines.append("")
    if transcript:
        lines += ["## Log tail", "", "```", *[str(l)[:300] for l in transcript[-40:]], "```", ""]
    lines.append(CLAUDE_STEPS)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# The observer
# ---------------------------------------------------------------------------
class Watcher:
    """One pass of `tick()` per poll. Every collaborator is injected, so the
    logic can be exercised without a server, a ledger or a network."""

    def __init__(self, *, list_active, is_live, make_report, ledger_path_for=None,
                 rc_for=None, transcript_for=None, log_path_for=None, now=time.time):
        self.list_active = list_active
        self.is_live = is_live
        # make_report(account_id, job_name, kind, run) -> report dict | None
        self.make_report = make_report
        self.ledger_path_for = ledger_path_for or (lambda a: None)
        # rc_for(account_id, job_name, started_epoch) -> int | None
        self.rc_for = rc_for or (lambda a, n, s: None)
        self.transcript_for = transcript_for or (lambda a, n: [])
        self.log_path_for = log_path_for or (lambda a, n: None)
        self.now = now
        self._live: dict = {}
        self._cursor: dict = {}          # account -> last audit_log id looked at
        self._offset: dict = {}          # (account, job) -> bytes of log already scanned
        self._swept_at = 0.0             # when sweep_cleared last ran
        self._gone: dict = {}            # run key -> when it was first seen gone with no exit code
        self._error_maintenance_at = 0.0

    def _collect_errors(self, account_id, job_name):
        try:
            import error_resolution
            path = self.log_path_for(account_id, job_name)
            if path and os.path.isfile(path):
                stamp = os.path.join(HERE, 'DEPLOYED_COMMIT')
                version = open(stamp, encoding='utf-8').read().strip() if os.path.isfile(stamp) else 'unknown'
                error_resolution.ingest_file(path, account_id, job_name, version)
        except Exception as exc:
            log.warning('structured error collection failed; legacy watcher continues: %s', exc)

    # -- who is running -------------------------------------------------
    def _observe(self) -> None:
        live = {}
        for j in self.list_active():
            if self.is_live(j):
                live[(j.get("account_id"), j["job_name"], j.get("pid"))] = j
        opened = {(r["account_id"], r["job_name"], r["pid"]): r for r in open_runs()}
        for key, j in live.items():
            if key not in opened:
                record_started(key[0], key[1], key[2], j.get("started_at"), chosen_users(j.get("argv")),
                               partial_services(j.get("argv")))
        for key, r in opened.items():
            if key in live:
                self._gone.pop(key, None)
                continue
            started = _epoch(r.get("started_at") or r.get("at"))
            rc = self.rc_for(key[0], key[1], started)
            if rc is None and self.now() - self._gone.setdefault(key, self.now()) < RC_GRACE_SEC:
                # main.py frees its slot a moment BEFORE it exits, so writing "not
                # observed" now beat the launcher's real exit code to the row, and the
                # first write wins: 24 of 35 live migrate runs read unobserved, and a
                # crash at the end of one was never called a crash. Give the launcher
                # its moment; only a launcher that is gone (a restart) leaves it unknown.
                continue
            self._gone.pop(key, None)
            record_finished(key[0], key[1], rc, key[2], r.get("started_at") or r.get("at"),
                            "" if rc is not None else "the process ended and no exit code was observed")
        self._gone = {k: v for k, v in self._gone.items() if k in opened}
        self._live = live

    # -- during a run -----------------------------------------------------
    def _watch_migration(self, account_id, job_name) -> None:
        path = self.ledger_path_for(account_id)
        if not path or not os.path.isfile(path):
            return
        with cpdb.ro(path) as c:
            top = c.execute("SELECT MAX(id) m FROM audit_log").fetchone()["m"] or 0
            last = self._cursor.get(account_id)
            self._cursor[account_id] = top
            if last is None:                    # first look: a baseline, not a burst
                return
            rows = c.execute(
                "SELECT item_type, substr(COALESCE(error_message,'(no message)'),1,160) msg,"
                " COUNT(*) n, COUNT(DISTINCT source_user) u FROM audit_log WHERE id > ? AND id <= ?"
                " AND status IN ('FAILED','BLOCKED') GROUP BY 1,2 ORDER BY n DESC LIMIT 5",
                (last, top)).fetchall()
        total = sum(r["n"] for r in rows)
        if total < BURST_MIN_FAILURES:
            return
        top_fam = rows[0]
        sev = "error" if total >= BURST_ERROR_FAILURES else "warn"
        summary = (f"{total:,} new failures since the last look while `{job_name}` runs. Largest: "
                   f"{top_fam['n']:,} x `{top_fam['item_type']}` across {top_fam['u']:,} user(s): "
                   f"{top_fam['msg']}")
        title = f"{job_name} is failing: {top_fam['msg'][:70]}"
        brief = write_brief(incident_id=None, title=title, summary=summary, account_id=account_id,
                            job_name=job_name, kind="failing", severity=sev, report=None,
                            transcript=self.transcript_for(account_id, job_name))
        open_incident(kind="failing", title=title, summary=summary, account_id=account_id,
                      job_name=job_name, severity=sev, brief_text=brief,
                      fingerprint=f"failing:{account_id}:{job_name}:{normalise(top_fam['msg'])}")

    def _watch_seed(self, account_id, job_name) -> None:
        path = self.log_path_for(account_id, job_name)
        if not path or not os.path.isfile(path):
            return
        key = (account_id, job_name)
        size = os.path.getsize(path)
        seen = self._offset.get(key)
        self._offset[key] = size
        if seen is None or size <= seen:        # baseline, or a truncated log of a new run
            return
        with open(path, "rb") as fh:
            fh.seek(seen)
            text = fh.read(size - seen).decode("utf-8", "replace")
        lines = text.splitlines()
        tb = [i for i, l in enumerate(lines) if l.startswith("Traceback")]
        if tb:
            chunk = lines[tb[0]: tb[0] + 15]
            title = f"{job_name}: Traceback in the log"
            summary = "The log grew a Traceback:\n\n    " + "\n    ".join(chunk)
            brief = write_brief(incident_id=None, title=title, summary=summary, account_id=account_id,
                                job_name=job_name, kind="traceback", severity="warn", report=None,
                                transcript=self.transcript_for(account_id, job_name))
            fp_line = next((l for l in reversed(chunk) if l and not l.startswith(" ")), chunk[-1])
            open_incident(kind="traceback", title=title, summary=summary, account_id=account_id,
                          job_name=job_name, severity="warn", brief_text=brief,
                          fingerprint=f"traceback:{account_id}:{job_name}:{normalise(fp_line)}")
        warn = [l for l in lines if re.match(r"^\s*!\s", l)]
        if len(warn) >= SEED_WARN_BURST:
            kinds: dict[str, int] = {}
            for l in warn:
                k = re.match(r"^\s*!\s+(\S+)", l).group(1)
                kinds[k] = kinds.get(k, 0) + 1
            worst, n = max(kinds.items(), key=lambda kv: kv[1])
            title = f"{job_name}: {len(warn)} new warnings, mostly `{worst}`"
            summary = f"{len(warn)} warning lines since the last look; {n} were `{worst}`. Example: {warn[0].strip()[:200]}"
            brief = write_brief(incident_id=None, title=title, summary=summary, account_id=account_id,
                                job_name=job_name, kind="failing", severity="warn", report=None,
                                transcript=self.transcript_for(account_id, job_name))
            open_incident(kind="failing", title=title, summary=summary, account_id=account_id,
                          job_name=job_name, severity="warn", brief_text=brief,
                          fingerprint=f"failing:{account_id}:{job_name}:{worst}")

    # -- when a run ends ---------------------------------------------------
    def _regrade_last_migration(self, aid) -> None:
        regrade_last_migration(aid, self.make_report)

    def _handle_finished(self, ev: dict) -> None:
        name, aid, rc = ev["job_name"], ev["account_id"], ev["rc"]
        if name in REGRADE_AFTER and rc == 0 and aid is not None:
            self._regrade_last_migration(aid)
        kind = report_kind(name)
        run = {"returnCode": rc, "startedAt": ev.get("started_at"), "finishedAt": ev["at"], "name": name,
               "users": users_of_run(aid, name, ev.get("pid"))}
        report = None
        if kind:
            try:
                report = self.make_report(aid, name, kind, run)
            except Exception as exc:      # noqa: BLE001 - recorded on the incident, not lost
                log.warning("report for %s failed: %s", name, exc)
                report = None
        transcript = self.transcript_for(aid, name)
        verdict = (report or {}).get("verdict")
        run_id = (report or {}).get("id")
        who = stopped_by(ev.get("pid"), _run_started(ev)) if rc not in (None, 0) else None
        if who:
            # A person pressed Stop (twice, for a SIGKILL): the run ended as asked.
            _feed(f"STOPPED account={aid} job={name} rc={rc} by {who}"
                  + (f" report={run_id}" if run_id else ""))
        elif rc not in (None, 0):
            how, why = f"signal {-rc}" if rc < 0 else f"code {rc}", not_ready(rc, transcript)
            title = f"{name} exited with {how}"
            summary = (f"`{name}` for account {aid} ended with exit {how}. "
                       + (f"Its report ({run_id}) verdict is {verdict}." if verdict else "No report could be built."))
            if why:      # refused before it began, by the look that every run starts with: nothing crashed
                title = NO_START.get(name, f"{name} could not start")
                summary = f"{why[0].upper()}{why[1:]}. Nothing was changed. Once that is put right, the next one goes on from there."
            brief = write_brief(incident_id=None, title=title, summary=summary, account_id=aid,
                                job_name=name, kind="crashed", severity="error", report=report,
                                transcript=transcript, rc=rc)
            open_incident(kind="crashed", title=title, summary=summary, account_id=aid, job_name=name,
                          fingerprint=f"crashed:{aid}:{name}:{rc}", severity="error", run_id=run_id,
                          brief_text=brief)
        elif verdict == "FAIL":
            failing = [r["id"] for r in report["benchmarks"]["results"] if r["status"] == "fail"]
            title = f"{name} finished but failed its benchmarks: {', '.join(failing[:3])}"
            summary = (f"`{name}` exited cleanly but the report ({run_id}) failed: {', '.join(failing)}. "
                       "A clean exit is not a good run.")
            brief = write_brief(incident_id=None, title=title, summary=summary, account_id=aid,
                                job_name=name, kind="verdict_fail", severity="error", report=report,
                                transcript=transcript, rc=rc)
            open_incident(kind="verdict_fail", title=title, summary=summary, account_id=aid, job_name=name,
                          fingerprint=f"verdict:{aid}:{name}:{','.join(sorted(failing))}",
                          severity="error", run_id=run_id, brief_text=brief)
        else:
            state = verdict or ("no report for this job" if not kind else "no report could be built")
            msg = f"{name} finished ({state}). Exit: {rc if rc is not None else 'not observed'}."
            if run_id:
                msg += f" Report {run_id} is on the Final Report tab."
            _feed(f"FINISHED account={aid} job={name} rc={rc} verdict={verdict} report={run_id}")
            if kind:                      # a success is worth one quiet note, not an incident
                try:
                    if not _scheduled_catch_up(aid, name):
                        notify.send(f"{name} finished: {verdict or 'no report'}", msg, "info")
                except Exception as exc:      # noqa: BLE001
                    log.warning("notify failed: %s", exc)
        mark_handled(ev["id"])

    # -- one pass ------------------------------------------------------------
    def tick(self) -> dict:
        """Look once. Returns what it did, for the caller to log."""
        self._observe()
        watched = 0
        for (aid, name, _pid) in list(self._live):
            try:
                self._collect_errors(aid, name)
                if name in ("migrate", "delta"):
                    self._watch_migration(aid, name); watched += 1
                elif name.startswith("seed"):
                    self._watch_seed(aid, name); watched += 1
            except Exception as exc:      # noqa: BLE001 - one bad look must not stop the next
                log.warning("watching %s for account %s failed: %s", name, aid, exc)
        finished = unhandled_finished()
        for ev in finished:
            try:
                self._collect_errors(ev['account_id'], ev['job_name'])
                self._handle_finished(ev)
            except Exception as exc:      # noqa: BLE001
                log.warning("handling finished run %s failed: %s", ev.get("id"), exc)
        closed = []
        if self.now() - self._swept_at >= SWEEP_SEC:
            self._swept_at = self.now()
            closed = sweep_cleared(self.ledger_path_for)
        try:
            import error_resolution
            stamp = os.path.join(HERE, 'DEPLOYED_COMMIT')
            version = open(stamp, encoding='utf-8').read().strip() if os.path.isfile(stamp) else 'unknown'
            error_resolution.drain_sources(version)
            error_resolution.sweep_verified(self.ledger_path_for)
            if self.now()-self._error_maintenance_at >= 3600:
                error_resolution.prune_events()
                self._error_maintenance_at=self.now()
        except Exception as exc:
            log.warning('error resolution observer failed: %s', exc)
        return {"live": len(self._live), "watched": watched, "finished": len(finished),
                "closed": len(closed)}
