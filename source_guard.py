"""
source_guard.py
===============
A migration's source must come out of it as it went in. This proves it, three ways,
for every protected source (a government's or a customer's):

1. Counts BEFOREHAND. `snapshot` records, per source user: every Drive file they own
   (id, name, modifiedTime), the mailbox's message total, the primary calendar's
   events and the contacts. Taken when a migration launches, if none exists yet.
2. A CHECK while the migration is open (`check`, every 10 minutes from the API):
   the same read again, compared with the snapshot -- a file gone, created or
   modified; a count that went down.
   Then each difference is looked up in the audit log by its file id (`explain`), so
   the two sources check each other: made by this tool, a person, Google itself, or
   not logged yet.
3. GOOGLE'S OWN AUDIT LOG since the last check (Reports API, read-only:
   admin.reports.audit.readonly, on every protected source's grant): any change
   made from this tool's own addresses -- learned from the token log, where every
   authorisation of this tool's client says where it came from -- is "Bitport
   changed this". A deletion by anyone else is listed as a person's activity.

Live, dharan.gov.np (2026-10-19): Google itself copied Forms into the source owners'
Drives when a Form, or its responses Sheet, was copied across organisations -- found by
exactly this comparison and confirmed in the audit log. Reads only, always.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone

log = logging.getLogger("source_guard")

# Audit events that only read. Everything else from this tool's addresses is a change.
READS = {"view", "download", "access_item_content", "preview", "print", "source_copy",
         "sync_item_content", "authorize",
         # A files.list with a query is logged as "search" (22 Nov 2026: four name lookups on a. stopped P3.7 run 8
         # as "changes"). It reads; on dharan every lookup by name would have stopped the run.
         "search"}
APPS = ("drive", "admin", "calendar")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_tables(db) -> None:
    with db.write() as c:
        c.execute("CREATE TABLE IF NOT EXISTS source_guard_snapshot (source_user TEXT PRIMARY KEY, "
                  "taken_at TEXT, state TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS source_guard_checks (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                  "checked_at TEXT, since TEXT, verdict TEXT, report TEXT)")


# -- reading the source -------------------------------------------------------
def _retried(fn):
    """A read with the migration's own backoff: one 429 ("Resource has been exhausted")
    made a whole check INCOMPLETE (live, info@'s contacts, 2026-10-23 18:20Z). What still
    cannot be read after the retries is an error, never a zero."""
    from resilience import retry_on_google_error
    return retry_on_google_error(max_retries=5)(fn)()


def read_user(auth, settings, user: str) -> dict:
    """One source user's state. A service that cannot be read is an error, never a zero."""
    import tally
    out: dict = {"files": {}, "counts": {}, "errors": {}}
    try:
        items: dict = {}
        _retried(lambda: tally.count_drive(auth.source_drive(user), settings, keep=items))
        out["files"] = {i: [v.get("name"), v.get("modifiedTime")] for i, v in items.items()}
    except Exception as exc:      # noqa: BLE001
        out["errors"]["drive"] = str(exc)[:200]
    for svc, fn in (("mail", lambda: auth.source_gmail(user).users().getProfile(userId="me").execute()
                     .get("messagesTotal")),
                    ("calendar", lambda: tally.count_calendar(auth.source_calendar(user))),
                    ("contacts", lambda: tally.count_contacts(auth.api("source", "people", user)))):
        try:
            out["counts"][svc] = _retried(fn)
        except Exception as exc:      # noqa: BLE001
            out["errors"][svc] = str(exc)[:200]
    return out


def _users(db) -> list[str]:
    return [r["source_email"] for r in db.all_identities() if r["entity_type"] == "user"]     # protected: left out


def _hidden_here(settings, user) -> bool:
    import domain_guard
    try:
        r = domain_guard.subject_record(user)
    except domain_guard.DomainGuardUnavailable:
        return False          # unreadable: compared as before (the guard never goes blind)
    return bool(r) and r["owner_account_id"] != domain_guard.acting_account(settings)


# Users are read GUARD_READERS at a time (rclone's "checkers"): one after another, a. -> b.'s 300 users took about 25
# minutes per snapshot or check, so the "every 2 minutes while a job runs" look could never keep its pace (13 Dec 2026).
GUARD_READERS = int(os.getenv("GUARD_READERS", "8"))


SERVICES = ("drive", "mail", "calendar", "contacts")


def _refused_everything(state: dict) -> bool:
    return set(SERVICES) <= set(state.get("errors") or {})


def _read_all(auth, settings, users: list[str], read) -> dict:
    """{user: state}, read in parallel; each worker builds its own clients (AuthManager keeps them per thread).
    The first batch is read alone: when every one of its users refused every read (a lapsed subscription, a revoked
    delegation), the rest are named unread rather than read -- a. after it lapsed took ~25 minutes a look, each of
    300 users retried five times on every service (24 Dec 2026). Unread is compared as nothing (compare skips a
    service in errors) and the look reads INCOMPLETE, never CLEAN."""
    from concurrent.futures import ThreadPoolExecutor

    def many(us):
        if len(us) < 2 or GUARD_READERS < 2:
            return {u: read(auth, settings, u) for u in us}
        with ThreadPoolExecutor(max_workers=GUARD_READERS, thread_name_prefix="guard") as pool:
            return dict(zip(us, pool.map(lambda u: read(auth, settings, u), us)))
    first = users[:max(GUARD_READERS, 3)]
    got = many(first)
    rest = users[len(first):]
    if rest and all(_refused_everything(got[u]) for u in first):
        sample = next(iter(got[first[0]]["errors"].values()), "")
        why = f"not read: the first {len(first)} users refused every read ({sample})"[:200]
        log.warning("source guard: %s; %d more left unread", why, len(rest))
        return {**got, **{u: {"files": {}, "counts": {}, "errors": {s: why for s in SERVICES}} for u in rest}}
    return {**got, **many(rest)} if rest else got


BASELINE = "BASELINE"


def _keep_unread(prev: dict, now: dict) -> dict:
    """A service that could not be read now keeps what the earlier baseline held for it (and its error, if it had
    one): an unreadable look must never become the baseline -- a. after it lapsed would have been remembered as 300
    empty users, and its next readable look as 300 users' worth of files created."""
    errs = now.get("errors") or {}
    if not errs:
        return now
    out = {"files": dict(now.get("files") or {}), "counts": dict(now.get("counts") or {}), "errors": {}}
    for svc, err in errs.items():
        if svc == "drive" and "drive" not in (prev.get("errors") or {}):
            out["files"] = dict(prev.get("files") or {})
        elif svc != "drive" and svc in (prev.get("counts") or {}):
            out["counts"][svc] = prev["counts"][svc]
        else:                     # nothing known before either: still unread
            out["errors"][svc] = err
    return out


def snapshot(auth, settings, db, read=read_user) -> dict:
    """Counts of everything, before. Replaces any earlier snapshot, except what cannot be read now (kept from it).
    Recorded as a BASELINE row, so the next look compares from here: with no row, a writer's mark stayed the newest
    and every look retook the whole baseline -- a.'s 300 users from 15 to 25 Dec, never once compared (lesson 105)."""
    ensure_tables(db)
    taken, n_files, kept = _now(), 0, 0
    rows = []
    users = _users(db)
    old = {r["source_user"]: json.loads(r["state"]) for r in db.conn.execute("SELECT * FROM source_guard_snapshot")}
    states = _read_all(auth, settings, users, read)
    for u in users:
        st = states[u]
        if st.get("errors") and u in old:
            st, kept = _keep_unread(old[u], st), kept + 1
        n_files += len(st["files"])
        rows.append((u, taken, json.dumps(st)))
    report = {"checkedAt": taken, "since": taken, "verdict": BASELINE, "users": len(rows), "files": n_files,
              "keptFromBefore": kept}
    with db.write() as c:
        c.execute("DELETE FROM source_guard_snapshot")
        c.executemany("INSERT INTO source_guard_snapshot VALUES (?,?,?)", rows)
        c.execute("INSERT INTO source_guard_checks(checked_at, since, verdict, report) VALUES (?,?,?,?)",
                  (taken, taken, BASELINE, json.dumps(report)))
    return {"takenAt": taken, "users": len(rows), "files": n_files, "keptFromBefore": kept}


def snapshot_taken(db) -> str | None:
    ensure_tables(db)
    r = db.conn.execute("SELECT MIN(taken_at) FROM source_guard_snapshot").fetchone()
    return r[0] if r else None


# -- comparing ------------------------------------------------------------------
def compare(before: dict, after: dict) -> list[dict]:
    """What changed for one user: files gone/created/modified, counts that went down.
    A count that went UP (mail arriving) is not a change this guard is about."""
    found = []
    b, a = before.get("files") or {}, after.get("files") or {}
    if "drive" not in (before.get("errors") or {}) and "drive" not in (after.get("errors") or {}):
        found += [{"what": "file gone (deleted or trashed)", "name": b[i][0], "id": i} for i in b.keys() - a.keys()]
        found += [{"what": "file created", "name": a[i][0], "id": i} for i in a.keys() - b.keys()]
        found += [{"what": "file modified", "name": a[i][0], "id": i, "from": b[i][1], "to": a[i][1]}
                  for i in b.keys() & a.keys() if b[i][1] != a[i][1]]
    for svc, was in (before.get("counts") or {}).items():
        now = (after.get("counts") or {}).get(svc)
        if isinstance(was, int) and isinstance(now, int) and now < was:
            found.append({"what": f"{svc} count went down", "from": was, "to": now})
    return found


# -- Google's audit log --------------------------------------------------------
def _reports(settings):
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    import verify_scopes
    creds = service_account.Credentials.from_service_account_file(
        settings.source_sa_key, scopes=[verify_scopes.SOURCE_AUDIT_SCOPE], subject=settings.source_admin)
    return build("admin", "reports_v1", credentials=creds, cache_discovery=False)


def _events(svc, app: str, since: str, filters: str | None = None):
    token = None
    while True:
        r = svc.activities().list(userKey="all", applicationName=app, startTime=since,
                                  maxResults=1000, pageToken=token,
                                  **({"filters": filters} if filters else {})).execute()
        for x in r.get("items", []):
            for e in x.get("events", []):
                p = {q["name"]: q.get("value", q.get("multiValue", q.get("boolValue")))
                     for q in e.get("parameters", [])}
                yield x, e, p
        token = r.get("nextPageToken")
        if not token:
            return


def seed_signed_in(settings, client_id: str, since: str, events=None) -> bool:
    """The seed's own key (separate_credentials: a client of its own) authorised since `since`, from anywhere: a seed
    is writing to this source, perhaps from another machine behind the same address (the VM's 300-user seed of a.,
    read on l3novo as "Bitport changed something", 28 Nov 2026)."""
    if events is None:
        svc = _reports(settings)
        events = lambda app: _events(svc, app, since)      # noqa: E731
    return any(str(p.get("client_id")) == str(client_id) for _x, _e, p in events("token"))


def _others_on(settings):
    """(actor, params) -> True when an audit event is another account's business on this source:
    it names a protected user of another account (d-*@a., account 8's), or -- when this source
    holds such users at all -- its actor is on neither of this pair's domains (the owner's run,
    copying as its own source's users into its staging drives here, from this same box)."""
    import domain_guard
    try:
        recs = domain_guard.subjects()
    except domain_guard.DomainGuardUnavailable:
        return lambda who, params: False      # unreadable: the guard skips nothing
    aid = domain_guard.acting_account(settings)
    src = (getattr(settings, "source_domain", "") or "").lower()
    pair = {src, (getattr(settings, "target_domain", "") or "").lower()}
    shared = any(r["domain"] == src and r["owner_account_id"] != aid for r in recs)

    def emails(v):
        for s in (v if isinstance(v, list) else [v]):
            if isinstance(s, str) and "@" in s:
                yield s

    def check(who, params) -> bool:
        if any(domain_guard.hidden(a, aid) for v in [who, *params.values()] for a in emails(v)):
            return True
        return bool(shared and who and "@" in who and who.rsplit("@", 1)[1].lower() not in pair)
    return check


def audit(settings, since: str, client_id: str, events=None) -> dict:
    """Changes in Google's own log since `since`: those made from this tool's addresses
    (its own token authorisations name them), and deletions by anyone else."""
    if events is None:
        svc = _reports(settings)
        events = lambda app: _events(svc, app, since)      # noqa: E731
    ours = {x.get("ipAddress") for x, e, p in events("token")
            if str(p.get("client_id")) == str(client_id) and x.get("ipAddress")}
    by_bitport, by_google, deletions = [], [], []
    others = _others_on(settings)
    logged = {app: list(events(app)) for app in APPS}
    # A file a person touched in this read is theirs: Google logs a person's upload with no address on its
    # upload/edit/acl/folder rows (designzgenius, 13 Dec 2026: creative@'s new .psd, its edit row from their own
    # address, stopped account 11 as "Google on its behalf"). Google's own writes are copies, never uploads.
    people = {p.get("doc_id") for x, e, p in logged["drive"]
              if p.get("doc_id") and (e.get("name") == "upload"
                                      or (x.get("ipAddress") and x.get("ipAddress") not in ours))}
    for app in APPS:
        for x, e, p in logged[app]:
            name, ip = e.get("name"), x.get("ipAddress")
            who = (x.get("actor") or {}).get("email")
            if others(who, p):
                continue      # another account's protected users, or its run (same box, same addresses)
            row = {"at": x["id"]["time"], "app": app, "event": name, "actor": who,
                   "item": p.get("doc_title") or p.get("SETTING_NAME") or p.get("event_title") or "",
                   "id": p.get("doc_id")}
            if ip in ours and name not in READS:
                by_bitport.append(row)
            elif app == "drive" and not ip and name not in READS and p.get("doc_id") not in people:
                # No address and no app: Google itself acting for a user -- live
                # (dharan, 10-19), the "Copy of" a Form a cross-organisation copy made.
                by_google.append(row)
            elif name in ("delete", "trash"):
                deletions.append(row)
    return {"bitportAddresses": sorted(ours), "byBitport": by_bitport, "byGoogle": by_google,
            "deletionsByOthers": deletions}


# -- the two sources, against each other -----------------------------------------
EXPLAIN_MAX = 50          # one filtered audit query per changed file; a flood is sampled


def explain(changes: list[dict], ours: set, events_for=None, settings=None, since: str = "") -> list[dict]:
    """Each difference the count found, looked up in Google's audit log by its file id:
    who made it -- this tool (its own address), a person (their address), or Google
    itself (no app, no address: live, dharan.gov.np's Form copies) -- or 'not in the
    log yet' (it lags), so the two sources check each other instead of only sitting side
    by side. Changes past EXPLAIN_MAX are marked unchecked, never assumed."""
    if events_for is None:
        svc = _reports(settings)

        def events_for(doc_id):
            # Every page, as the main audit read does: the newest 200 events of a much-viewed file could all be
            # views, and its writer read "not in Google's audit log yet" at every check (lesson 119).
            for x, e, _ in _events(svc, "drive", since, filters=f"doc_id=={doc_id}"):
                yield x, e
    out = []
    for i, c in enumerate(changes):
        c = dict(c)
        if not c.get("id"):
            out.append(c)
            continue
        if i >= EXPLAIN_MAX:
            c["by"] = "not looked up (too many changes in one check)"
            out.append(c)
            continue
        made = [(x, e) for x, e in events_for(c["id"]) if e.get("name") not in READS]
        if not made:
            c["by"] = "not in Google's audit log yet (it can lag) -- looked up again next check"
        else:
            x, e = made[0]
            ip, who = x.get("ipAddress"), (x.get("actor") or {}).get("email")
            c["by"] = (f"this tool ({e.get('name')} as {who})" if ip in ours
                       else f"a person: {who} from {ip} ({e.get('name')})" if ip
                       else f"Google itself, on {who}'s behalf ({e.get('name')}, no app, no address)")
            c["byTool"] = ip in ours
        out.append(c)
    return out


# -- the check ------------------------------------------------------------------
# Google stamps an audit event when it logs it, a little after the change, and the baseline's start is kept to the
# second: a write made just before a baseline (21:45:15.87) read 21:45:16.062 against a baseline of 21:45:16 and
# stopped run 15 (incident #266, 23 Nov 2026). The count began at that second, so the change is already in it.
# ponytail: a fixed skew; a change in the first seconds after a baseline goes unread by the log (the recount still sees it).
AUDIT_SKEW_SEC = 3


def audit_floor(taken: str) -> str:
    """Where the audit log is read from for a baseline taken at `taken`."""
    from datetime import datetime, timedelta, timezone
    t = datetime.fromisoformat(str(taken).replace("Z", "+00:00"))
    t = t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    return (t + timedelta(seconds=AUDIT_SKEW_SEC)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def check(auth, settings, db, client_id: str, read=read_user, audit_fn=audit, explain_fn=None) -> dict:
    """Compare every user with the snapshot, and read the audit log since the last check
    (or the snapshot). CHANGED if anything differs or Bitport changed anything; CLEAN if
    nothing did and the log was read; INCOMPLETE if any part could not be read."""
    ensure_tables(db)
    snap = {r["source_user"]: json.loads(r["state"])
            for r in db.conn.execute("SELECT * FROM source_guard_snapshot")}
    if not snap:
        return {"verdict": "NO_SNAPSHOT"}
    last = db.conn.execute("SELECT MAX(checked_at) FROM source_guard_checks").fetchone()[0]
    prev = db.conn.execute("SELECT report FROM source_guard_checks ORDER BY id DESC LIMIT 1").fetchone()
    was_unreadable = bool(prev and json.loads(prev[0] or "{}").get("sourceUnreadable"))
    taken = min(r[0] for r in db.conn.execute("SELECT taken_at FROM source_guard_snapshot"))
    # Never before the baseline: a check from before a re-taken baseline would replay what the baseline holds.
    floor = audit_floor(taken)
    since = max(last, floor, key=lambda t: audit_floor(t)) if last else floor
    changes, unread = [], []
    left = {r["source_email"] for r in db.all_identities() if r["entity_type"] == "left"}      # nobody can (people_left)
    looked = [u for u in snap if u not in left and not _hidden_here(settings, u)]      # another account's protected users: never read
    afters = _read_all(auth, settings, looked, read)
    for u in looked:
        before, after = snap[u], afters[u]
        if after["errors"]:
            unread.append({"user": u, "errors": after["errors"]})
        changes += [{"user": u, **c} for c in compare(before, after)]
    try:
        log_part = audit_fn(settings, since, client_id)
    except Exception as exc:      # noqa: BLE001 - said, never taken as "nothing happened"
        log_part = {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    if changes and not log_part.get("error"):
        # Source one (the count) explained by source two (the log), file by file -- from
        # the snapshot on, since a count difference can predate the last check.
        first = min(r[0] for r in db.conn.execute("SELECT taken_at FROM source_guard_snapshot"))
        try:
            changes = (explain_fn or (lambda ch, ours: explain(ch, ours, settings=settings, since=first)))(
                changes, set(log_part.get("bitportAddresses") or []))
        except Exception as exc:      # noqa: BLE001
            log_part["explainError"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    by_tool = [c for c in changes if c.get("byTool")]
    verdict = ("CHANGED" if changes or log_part.get("byBitport")
               else "INCOMPLETE" if unread or log_part.get("error") else "CLEAN")
    report = {"checkedAt": _now(), "since": since, "verdict": verdict, "changes": changes[:500],
              "changeCount": len(changes), "changedByTool": len(by_tool), "unread": unread,
              "auditLog": log_part,
              # Every user refused every read: a lapsed or suspended subscription, or delegation removed (lesson 91).
              "sourceUnreadable": bool(looked) and all(_refused_everything(afters[u]) for u in looked),
              "wasUnreadable": was_unreadable}
    with db.write() as c:
        c.execute("INSERT INTO source_guard_checks(checked_at, since, verdict, report) VALUES (?,?,?,?)",
                  (report["checkedAt"], since, verdict, json.dumps(report)))
    return report


WRITER = "WRITER"
WRITERS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "source_writers")


def writer_window(domain: str) -> tuple | None:
    """(started, ended) of the last seed or wipe of this source, from the mark the writer leaves
    (seed_sandbox._mark_writer); ended is now while its process lives, the mark's own time if it died unmarked.
    A short seed between two looks of the guard was read back as Bitport's (VM #39, 29 Nov 2026: 16 s, 2 Sites)."""
    path = os.path.join(WRITERS_DIR, f"{(domain or '').lower()}.json")
    try:
        with open(path, encoding="utf-8") as fh:
            mark = json.load(fh)
    except (OSError, ValueError):
        return None
    ended = mark.get("ended")
    if not ended:
        try:
            os.kill(int(mark.get("pid") or 0), 0)
            ended = _now()
        except (OSError, ValueError):
            ended = datetime.fromtimestamp(os.path.getmtime(path), timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return mark.get("started"), ended


def last_checked(db) -> str | None:
    try:
        ensure_tables(db)
        return db.conn.execute("SELECT MAX(checked_at) FROM source_guard_checks").fetchone()[0]
    except Exception:      # noqa: BLE001 - unreadable: no last look to compare a writer's window with
        return None


def note_writer(db, why: str) -> None:
    """A seed or wipe of this (declared-sandbox) source is writing to it on purpose: the guard stands down, and says
    so here. The row moves the audit cursor on (check() reads from the newest row), and the next check retakes the
    baseline (writer_was_last). Skipped silently, the guard later read a whole seed's 177,727 writes as Bitport's
    (l3novo account 5, #380, 28 Nov 2026). One row while the writer runs: its time is moved on, not repeated."""
    ensure_tables(db)
    now = _now()
    row = json.dumps({"checkedAt": now, "since": now, "verdict": WRITER, "why": why})
    with db.write() as c:
        last = c.execute("SELECT id, verdict FROM source_guard_checks ORDER BY id DESC LIMIT 1").fetchone()
        if last and last[1] == WRITER:
            c.execute("UPDATE source_guard_checks SET checked_at=?, since=?, report=? WHERE id=?", (now, now, row, last[0]))
        else:
            c.execute("INSERT INTO source_guard_checks(checked_at, since, verdict, report) VALUES (?,?,?,?)",
                      (now, now, WRITER, row))


def writer_was_last(db) -> bool:
    """The newest guard row is a writer's: the source's counts moved on purpose, so the next look is a new baseline."""
    try:
        ensure_tables(db)
        r = db.conn.execute("SELECT verdict FROM source_guard_checks ORDER BY id DESC LIMIT 1").fetchone()
    except Exception:      # noqa: BLE001 - unreadable: compare as usual (never a reason to skip a check)
        return False
    return bool(r) and r[0] == WRITER


def latest(db) -> dict:
    ensure_tables(db)
    r = db.conn.execute("SELECT report FROM source_guard_checks ORDER BY id DESC LIMIT 1").fetchone()
    return {"snapshotTakenAt": snapshot_taken(db),
            "snapshotUsers": db.conn.execute("SELECT COUNT(*) FROM source_guard_snapshot").fetchone()[0],
            "latest": json.loads(r[0]) if r else None,
            "firstChangedAt": _first_changed_at(db)}


def _first_changed_at(db):
    """checked_at of the earliest check in the current unbroken run of CHANGED verdicts."""
    first = None
    for at, verdict in db.conn.execute("SELECT checked_at, verdict FROM source_guard_checks ORDER BY id DESC"):
        if verdict != "CHANGED":
            break
        first = at
    return first
