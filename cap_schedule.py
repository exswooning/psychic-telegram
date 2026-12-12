"""cap_schedule.py -- Drive in batches under Google's daily copy limit, run by Bitport itself.

On a. -> b. (Dec 2026) Google refused copies tenant-wide once about 1.1 TB had been copied in a rolling
24 h (probed: the limit is on copies made on the SOURCE tenant). The run that hits it fails thousands of files
with 403 userRateLimitExceeded; the allowance returns when the oldest copies age out. A person -- then a script
outside the repo -- cut the users into batches, started one, stopped it when refusals piled up, slept, and
tried again. This is that, as a product feature: a plan of batches in the account's own ledger, advanced by
`tick()` once a minute (api_server._cap_schedule_loop), which only DECIDES. The API starts and stops processes.

Rules:
  * a batch is a Drive-only run for chosen users, sized to a budget (CAP_DAILY_GB, default 700 -- measured limit
    ~1.1-1.4 TB; the margin is the point);
  * a storm of refused copies (CAP_STORM_FAILS in 90 s, counted from this batch's own start) stops the run -- SIGINT,
    then a forced kill if it still lives after 90 s -- and the scheduler sleeps until the oldest burst of copies
    in the last 24 h has aged out (`wake_time`), written to the ledger so a restart resumes the sleep;
  * a run that ends with users not DONE is tried again after 5 minutes, five tries at most, then the leftovers
    go to the final full run (never silently dropped: the batch's note names how many);
  * NOTHING is batched up front: a plain run goes on as one run. Only when it meets the limit -- refused copies piling up
    across the tenant's users, `detect_limit` -- does Bitport stop it, cut the users not yet DONE into batches (`auto_plan`),
    sleep until the allowance is back and run them in turn; once every batch has had its turn it is a plain run again
    (`CAP_AUTO=0` turns the detection off; a plan a person made still runs as before);
  * a person's Stop (an audited Stop naming the run's pid) PAUSES the schedule; nothing restarts it but a person;
  * nothing starts while another migrate/delta job of the account is live or queued, or while a deploy is waiting for the box to go
    idle (logs/deploy_pending, which `WAIT_FOR_GAP=<min> ./sync_vps.sh` touches);
  * sleep work gives way: when the wake time comes while it still runs, it is stopped (SIGINT, then a kill) so the Drive batch
    starts on time; what it did not reach is left for the next sleep or the final run;
  * while it sleeps at the limit it uses the time for work that copies no Drive data (`sleep_services`: contacts and tasks, plus
    Gmail settings) for the users whose Drive is DONE -- once per sleep, never retried: leftovers go to the final full run.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

FMT = "%Y-%m-%dT%H:%M:%SZ"
DEFAULT_DAILY_GB = float(os.getenv("CAP_DAILY_GB", "700"))
STORM_FAILS = int(os.getenv("CAP_STORM_FAILS", "40"))
STORM_WINDOW_SEC = 90
AUTO = os.getenv("CAP_AUTO", "1") != "0"        # a plain run is never batched until Google's limit shows; 0 = only a plan a person made
STORM_USERS = int(os.getenv("CAP_STORM_USERS", "3"))    # "tenant-wide": refusals reach this many users (or all the run is copying for)
RETRY_SEC = 300             # a run that ended with users left: look again in 5 minutes
START_FAIL_SEC = 600        # a start the API refused: try again in 10 minutes
STARTUP_GRACE_SEC = 120     # a run just started may not be in the admission table yet
FORCE_AFTER_SEC = 90        # a Stop that has not ended the run by now is a kill
MAX_TRIES = 5
BURST_GAP = timedelta(minutes=30)
WINDOW_MARGIN = timedelta(hours=24, minutes=5)
MIN_WAIT = timedelta(minutes=15)
RUN_JOBS = ("migrate", "delta", "link-rewrite")
SEED_FALLBACK_BYTES = 1 << 30

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS cap_batches (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL DEFAULT '', "
    "users TEXT NOT NULL, est_bytes INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'PENDING', "
    "tries INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '', started_at TEXT, stormed_at TEXT, "
    "stop_asked_at TEXT, pid INTEGER, updated_at TEXT, services TEXT NOT NULL DEFAULT '[\"drive\"]')",
    "CREATE TABLE IF NOT EXISTS cap_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
)


def parse(ts: str) -> datetime:
    return datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime(FMT)


def ensure_tables(db) -> None:
    with db.write() as c:
        for stmt in _SCHEMA:
            c.execute(stmt)
        if "services" not in {r[1] for r in c.execute("PRAGMA table_info(cap_batches)")}:      # a ledger from before sleep work
            c.execute("ALTER TABLE cap_batches ADD COLUMN services TEXT NOT NULL DEFAULT '[\"drive\"]'")


def has_plan(path: str) -> bool:
    """Cheap, read-only: does this ledger hold a batch still to run? (No schema change on a ledger that has none.)"""
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return False
    try:
        return bool(c.execute("SELECT 1 FROM cap_batches WHERE status != 'DONE' LIMIT 1").fetchone())
    except sqlite3.Error:
        return False
    finally:
        c.close()


def _get(db, key: str, default: str | None = None) -> str | None:
    row = db.conn.execute("SELECT value FROM cap_state WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def _put(db, key: str, value: str | None) -> None:
    with db.write() as c:
        if value is None:
            c.execute("DELETE FROM cap_state WHERE key=?", (key,))
        else:
            c.execute("INSERT INTO cap_state(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, value))


def _row(db, where: str, args=()) -> dict | None:
    cur = db.conn.execute(f"SELECT * FROM cap_batches WHERE {where} ORDER BY id LIMIT 1", args)
    row = cur.fetchone()
    return dict(zip([d[0] for d in cur.description], row)) if row else None


def _update(db, batch_id: int, now: datetime, **cols) -> None:
    cols["updated_at"] = iso(now)
    with db.write() as c:
        c.execute(f"UPDATE cap_batches SET {', '.join(k + '=?' for k in cols)} WHERE id=?", (*cols.values(), batch_id))


# ---- planning -------------------------------------------------------------------------------------------

def plan_batches(sizes: dict[str, int], budget: int) -> list[list[str]]:
    """First-fit decreasing: biggest users first, each into the first batch it fits. A user larger than the budget is a
    batch of one (the run still goes: its copies are refused at the limit and it finishes on a later day)."""
    bins: list[list] = []
    for user, size in sorted(sizes.items(), key=lambda kv: (-kv[1], kv[0])):
        for b in bins:
            if size <= b[0]:
                b[0] -= size
                b[1].append(user)
                break
        else:
            bins.append([budget - size, [user]])
    return [sorted(b[1]) for b in bins]


def user_sizes(db, users: list[str]) -> tuple[dict[str, int], int]:
    """Each user's Drive bytes from the newest source scan (discovery); a user the scan did not size gets the median,
    or 1 GiB with no scan at all. Returns (sizes, how many came from a scan)."""
    got: dict[str, int] = {}
    try:
        for u, total in db.conn.execute(
                "SELECT d.source_user, d.total_bytes FROM discovery d JOIN (SELECT source_user, MAX(scanned_at) m "
                "FROM discovery GROUP BY source_user) l ON d.source_user=l.source_user AND d.scanned_at=l.m"):
            got[u.lower()] = int(total or 0)
    except sqlite3.Error:
        pass
    known = sorted(v for v in got.values() if v > 0)
    fill = known[len(known) // 2] if known else SEED_FALLBACK_BYTES
    return {u: (got.get(u.lower()) or fill) for u in users}, sum(1 for u in users if got.get(u.lower()))


def pending_users(db) -> list[str]:
    return [r[0] for r in db.conn.execute(
        "SELECT source_email FROM identity_map WHERE entity_type='user' AND status != 'DONE' ORDER BY source_email")]


def save_plan(db, batches: list[list[str]], sizes: dict[str, int], options: dict | None = None,
              now: datetime | None = None) -> list[int]:
    """Replace every batch still PENDING with this plan; DONE and RUNNING batches stay."""
    now = now or datetime.now(timezone.utc)
    ensure_tables(db)
    ids = []
    with db.write() as c:
        c.execute("DELETE FROM cap_batches WHERE status='PENDING'")
        for users in batches:
            cur = c.execute("INSERT INTO cap_batches(users, est_bytes, updated_at) VALUES (?,?,?)",
                            (json.dumps(users), sum(sizes.get(u, 0) for u in users), iso(now)))
            c.execute("UPDATE cap_batches SET name=? WHERE id=?", (f"batch-{cur.lastrowid}", cur.lastrowid))
            ids.append(cur.lastrowid)
    if options is not None:
        _put(db, "options", json.dumps(options))
    return ids


def clear(db) -> int:
    """Drop the batches not yet started (a RUNNING one finishes; DONE ones are the record)."""
    ensure_tables(db)
    with db.write() as c:
        n = c.execute("DELETE FROM cap_batches WHERE status='PENDING'").rowcount
    _put(db, "wake_at", None)
    return n


def options(db) -> dict:
    try:
        return json.loads(_get(db, "options", "{}") or "{}")
    except ValueError:
        return {}


# ---- the limit --------------------------------------------------------------------------------------------

def wake_time(stamps: list[datetime], now: datetime) -> datetime:
    """When the allowance is back: the first burst of copies in the last 24 h -- copies less than BURST_GAP apart -- has
    aged out, plus five minutes. At least 15 minutes from now, so a refusal is never retried at once."""
    if not stamps:
        return now + timedelta(hours=1)
    stamps = sorted(stamps)
    end = stamps[0]
    for t in stamps[1:]:
        if t - end > BURST_GAP:
            break
        end = t
    return max(end + WINDOW_MARGIN, now + MIN_WAIT)


def copies_in_window(db, now: datetime) -> list[datetime]:
    since = iso(now - timedelta(hours=24))
    return [parse(r[0]) for r in db.conn.execute(
        "SELECT timestamp FROM audit_log WHERE item_type='file' AND status='SUCCESS' AND timestamp>=? ORDER BY timestamp",
        (since,))]


def copied_bytes_24h(db, now: datetime) -> int:
    try:
        hour = (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H")
        return int(db.conn.execute("SELECT COALESCE(SUM(bytes_sent),0) FROM upload_ledger WHERE day_utc>=?", (hour,)).fetchone()[0])
    except sqlite3.Error:
        return 0


def refused_since(db, since: datetime) -> int:
    return int(db.conn.execute(
        "SELECT COUNT(*) FROM audit_log WHERE item_type='file' AND status='FAILED' AND timestamp>=? "
        "AND error_message LIKE '%userRateLimitExceeded%'", (iso(since),)).fetchone()[0])


def detect_limit(db, job: dict, now: datetime) -> int:
    """How many copies Google refused for the daily limit in the last 90 s of this run, when it is tenant-wide -- else 0.
    Tenant-wide: at least STORM_FAILS refusals, from at least STORM_USERS users, or from every user the run copied for in
    that window when that is fewer (one user refused while the others copy is not the tenant's limit)."""
    since = max(now - timedelta(seconds=STORM_WINDOW_SEC), parse(job.get("started_at") or iso(now - timedelta(seconds=STORM_WINDOW_SEC))))
    n = refused_since(db, since)
    if n < STORM_FAILS:
        return 0
    refused = db.conn.execute(
        "SELECT COUNT(DISTINCT source_user) FROM audit_log WHERE item_type='file' AND status='FAILED' AND timestamp>=? "
        "AND error_message LIKE '%userRateLimitExceeded%'", (iso(since),)).fetchone()[0]
    active = db.conn.execute("SELECT COUNT(DISTINCT source_user) FROM audit_log WHERE item_type='file' AND timestamp>=?",
                             (iso(since),)).fetchone()[0]
    return n if refused >= min(STORM_USERS, max(active, 1)) else 0


def auto_plan(db, live: list[dict], now: datetime) -> dict:
    """An account with no plan and a run going: the limit showing is the one reason to batch. Cuts the users not yet DONE into
    batches, sets the sleep, and asks for the run to be stopped; `tick` takes it from there once the run is gone."""
    mine = [j for j in live if j.get("job_name") in RUN_JOBS]
    if not AUTO or not mine:
        return _idle("no run, or batching only on a limit is off")
    n = max((detect_limit(db, j, now) for j in mine), default=0)
    if not n:
        return _idle("the run is copying within the limit")
    users = pending_users(db)
    sizes, _ = user_sizes(db, users)
    batches = plan_batches(sizes, int(DEFAULT_DAILY_GB * 1024 ** 3))
    save_plan(db, batches, sizes, {"sleep_services": list(SLEEP_SERVICES)}, now)
    wake = wake_time(copies_in_window(db, now), now)
    _put(db, "wake_at", iso(wake))
    _put(db, "wake_kind", "limit")
    return {"do": "stop", "pids": [j["pid"] for j in mine if j.get("pid")],
            "why": f"{n} copies refused in {STORM_WINDOW_SEC} s across the tenant: the daily limit is spent; "
                   f"{len(users)} user(s) go into {len(batches)} batch(es) from {iso(wake)}"}


# ---- the state machine ------------------------------------------------------------------------------------

def _idle(why: str) -> dict:
    return {"do": "idle", "why": why}


SLEEP_SERVICES = ("contacts", "tasks", "link_rewrite")   # calendar waits for Drive: an event links to files that may not be copied yet
LINK_REWRITE = "link_rewrite"   # mail the DMS delivered, rewritten once EVERY file it links to has landed (dms_link_rewrite --complete-only)


def is_sleep_work(batch: dict) -> bool:
    return json.loads(batch.get("services") or '["drive"]') != ["drive"]


def users_missing(db, services, users=None) -> list[str]:
    """DONE users whose per-service record lacks any of `services`."""
    want = set(services)
    out = []
    for email, done in db.conn.execute(
            "SELECT source_email, services_done FROM identity_map WHERE entity_type='user' AND status='DONE' ORDER BY source_email"):
        if (users is None or email in users) and not want <= {x for x in (done or "").split(",") if x}:
            out.append(email)
    return out


def mail_delivered_users(db) -> list[str]:
    """Users whose newest mailbox count verdict says their mail is on the target."""
    from mail_completion import OK_VERDICTS
    latest: dict[str, str] = {}
    try:
        for (report,) in db.conn.execute("SELECT report FROM mail_count_checks ORDER BY checked_at DESC"):
            for u in json.loads(report).get("users") or []:
                latest.setdefault(u.get("source") or "", u.get("verdict") or "")
    except (sqlite3.Error, ValueError, TypeError, AttributeError):
        return []
    return sorted(u for u, v in latest.items() if u and v in OK_VERDICTS)


def _sleep_work(db, now: datetime, wake: str) -> dict | None:
    """Start work that copies nothing Drive counts, once per sleep and per kind. None when there is none to do or it already ran:
    contacts/tasks for finished users, then the link mail whose files have all landed."""
    if _get(db, "wake_kind", "limit") != "limit":
        return None     # a five-minute retry wait is not a sleep at the limit (7 Dec 2026: contacts/tasks started, then were stopped)
    chosen = [x for x in (options(db).get("sleep_services") or []) if x in SLEEP_SERVICES]
    for services, key, pick in (([x for x in chosen if x != LINK_REWRITE], "sleepwork_for", None),
                                ([LINK_REWRITE] if LINK_REWRITE in chosen else [], "sleepwork_link_for", mail_delivered_users)):
        if not services or _get(db, key) == wake:
            continue
        _put(db, key, wake)
        users = pick(db) if pick else users_missing(db, services)
        if not users:
            continue
        with db.write() as c:
            cur = c.execute("INSERT INTO cap_batches(name, users, status, note, started_at, updated_at, services) VALUES (?,?,?,?,?,?,?)",
                            ("sleep-work", json.dumps(users), "RUNNING", f"{'/'.join(services)} for {len(users)} users",
                             iso(now), iso(now), json.dumps(services)))
        return _row(db, "id=?", (cur.lastrowid,))
    return None


def _finish_run(db, batch: dict, now: datetime, ended_by_person) -> None:
    """The run of a RUNNING batch is gone: decide what that meant."""
    bid = batch["id"]
    if is_sleep_work(batch) and json.loads(batch["services"]) == [LINK_REWRITE]:
        _update(db, bid, now, status="DONE", tries=1, pid=None,
                note="link mail whose files had all landed was rewritten; the rest waits for the final pass")
        return
    if is_sleep_work(batch):          # no retries and no limit logic: it copies nothing Drive counts
        left = users_missing(db, json.loads(batch["services"]), json.loads(batch["users"]))
        _update(db, bid, now, status="DONE", tries=1, pid=None,
                note=f"{len(left)} user(s) not finished: left for the final full run" if left else "every user finished")
        return
    if batch["stormed_at"]:
        wake = wake_time(copies_in_window(db, now), now)
        _put(db, "wake_at", iso(wake))
        _put(db, "wake_kind", "limit")
        _update(db, bid, now, status="PENDING", note=f"stopped at the daily limit; resumes {iso(wake)}",
                stormed_at=None, stop_asked_at=None, pid=None)
        return
    if ended_by_person(batch):
        _put(db, "paused", "1")
        _update(db, bid, now, status="PENDING", note="a person stopped this run: the schedule is paused",
                stop_asked_at=None, pid=None)
        return
    left = set(u.lower() for u in pending_users(db)) & set(u.lower() for u in json.loads(batch["users"]))
    tries = batch["tries"] + 1
    if not left:
        _update(db, bid, now, status="DONE", tries=tries, note="every user DONE", pid=None)
    elif tries >= MAX_TRIES:
        _update(db, bid, now, status="DONE", tries=tries, pid=None,
                note=f"{len(left)} user(s) not DONE after {tries} tries: left for the final full run")
    else:
        _put(db, "wake_at", iso(now + timedelta(seconds=RETRY_SEC)))
        _put(db, "wake_kind", "retry")
        _update(db, bid, now, status="PENDING", tries=tries, pid=None,
                note=f"{len(left)} user(s) left; trying again in {RETRY_SEC // 60} minutes")


def tick(db, live: list[dict], now: datetime, ended_by_person=lambda batch: False, queued: bool = False,
         deploy_waiting: bool = False) -> dict:
    """One look. Changes the ledger's state, never a process; returns what the caller should do:
    {"do": "idle", "why"}, {"do": "start", "batch"}, {"do": "stop", "pids", "why"}, {"do": "force_stop", "pids"}."""
    ensure_tables(db)
    if _get(db, "paused") == "1":
        return _idle("paused: a person stopped a run, or paused the schedule")
    mine = [j for j in live if j.get("job_name") in RUN_JOBS]
    running = _row(db, "status='RUNNING'")
    if mine:
        if running and running["stop_asked_at"]:
            if (now - parse(running["stop_asked_at"])).total_seconds() > FORCE_AFTER_SEC:
                return {"do": "force_stop", "pids": [j["pid"] for j in mine if j.get("pid")]}
        elif running and is_sleep_work(running):
            wake = _get(db, "wake_at")
            if wake and now >= parse(wake):
                # The allowance is back: sleep work gives way to the Drive batch (it was slower than the sleep, 7 Dec 2026).
                _update(db, running["id"], now, stop_asked_at=iso(now))
                return {"do": "stop", "pids": [j["pid"] for j in mine if j.get("pid")],
                        "why": "the daily limit has lifted: the sleep work stops so the next Drive batch can start"}
        elif running:
            since = max(now - timedelta(seconds=STORM_WINDOW_SEC), parse(running["started_at"] or iso(now)))
            n = refused_since(db, since)
            if n >= STORM_FAILS:
                _update(db, running["id"], now, stormed_at=iso(now), stop_asked_at=iso(now))
                return {"do": "stop", "pids": [j["pid"] for j in mine if j.get("pid")],
                        "why": f"{n} copies refused in {STORM_WINDOW_SEC} s: the daily limit is spent ({running['name']})"}
        return _idle("a run is going")
    if running:
        if queued or (now - parse(running["started_at"] or iso(now))).total_seconds() < STARTUP_GRACE_SEC:
            return _idle("the run is starting or queued")
        _finish_run(db, running, now, ended_by_person)
        if _get(db, "paused") == "1":
            return _idle("paused: a person stopped the run")
    elif queued:
        return _idle("another run is queued for this account")
    if deploy_waiting:
        return _idle("a deploy is waiting for an idle box: nothing new starts")
    wake = _get(db, "wake_at")
    if wake and now < parse(wake):
        work = _sleep_work(db, now, wake)
        return {"do": "start", "batch": work} if work else _idle(f"sleeping until {wake}")
    if wake:
        _put(db, "wake_at", None)
    nxt = _row(db, "status='PENDING'")
    if not nxt:
        if _get(db, "complete_at") is None and _row(db, "status='DONE'"):
            _put(db, "complete_at", iso(now))
        return _idle("every batch has had its turn")
    _put(db, "complete_at", None)
    _update(db, nxt["id"], now, status="RUNNING", started_at=iso(now), stormed_at=None, stop_asked_at=None, pid=None)
    nxt.update(status="RUNNING", started_at=iso(now))
    return {"do": "start", "batch": nxt}


def mark_started(db, batch_id: int, pid: int | None, now: datetime | None = None) -> None:
    _update(db, batch_id, now or datetime.now(timezone.utc), pid=pid)


def start_failed(db, batch_id: int, why: str, now: datetime | None = None) -> None:
    """The API refused or could not start the batch: back to PENDING, tried again in 10 minutes."""
    now = now or datetime.now(timezone.utc)
    row = _row(db, "id=?", (batch_id,))
    if row and is_sleep_work(row):      # one try per sleep, never queued as if it were a Drive batch
        _update(db, batch_id, now, status="DONE", pid=None, note=f"could not start ({why[:160]}): left for the final full run")
        return
    _put(db, "wake_at", iso(now + timedelta(seconds=START_FAIL_SEC)))
    _put(db, "wake_kind", "retry")
    _update(db, batch_id, now, status="PENDING", pid=None, note=f"could not start ({why[:160]}); trying again in "
            f"{START_FAIL_SEC // 60} minutes")


def set_paused(db, paused: bool) -> None:
    ensure_tables(db)
    _put(db, "paused", "1" if paused else None)


def set_first_wake(db, wake: datetime | None) -> None:
    ensure_tables(db)
    _put(db, "wake_at", iso(wake) if wake else None)
    _put(db, "wake_kind", "limit" if wake else None)


def view(db, now: datetime | None = None) -> dict:
    """What the Jobs page and `GET /api/v2/cap-schedule` show."""
    now = now or datetime.now(timezone.utc)
    ensure_tables(db)
    cur = db.conn.execute("SELECT * FROM cap_batches ORDER BY id")
    cols = [d[0] for d in cur.description]
    batches = []
    for r in cur.fetchall():
        b = dict(zip(cols, r))
        batches.append({"id": b["id"], "name": b["name"], "status": b["status"], "users": len(json.loads(b["users"])),
                        "services": json.loads(b.get("services") or '["drive"]'),
                        "estGb": round(b["est_bytes"] / 1024 ** 3, 1), "tries": b["tries"], "note": b["note"],
                        "startedAt": b["started_at"]})
    return {"paused": _get(db, "paused") == "1", "wakeAt": _get(db, "wake_at"), "completeAt": _get(db, "complete_at"),
            "options": options(db), "dailyGb": DEFAULT_DAILY_GB, "copiedGb24h": round(copied_bytes_24h(db, now) / 1024 ** 3, 1),
            "batches": batches}
