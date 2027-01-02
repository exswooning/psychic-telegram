"""Durable, bounded automatic repairs for one finished user's verification.

Only explicitly enabled accounts are backfilled. An unchanged finding gets one
attempt, including after a restart. Old abbreviated findings are freshly verified
by the normal admitted verifier before any writes are considered.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import sqlite3
import time

from db import not_there, utc_now
from link_rewrite import OLD_LINKS_INSIDE
from verification_reads import status_of

TERMINAL_QUEUE_STATES = ("RESOLVED", "OUT_OF_SCOPE")
ACTIVE_QUEUE_SQL = "state NOT IN ('RESOLVED','OUT_OF_SCOPE')"


def ensure(db):
    with db.write() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS verification_repair_policy (
            id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS verification_repairs (
            source_user TEXT NOT NULL, fingerprint TEXT NOT NULL,
            state TEXT NOT NULL, owner_pid INTEGER, started_at TEXT,
            finished_at TEXT, summary TEXT, PRIMARY KEY(source_user, fingerprint))""")
        conn.execute("""CREATE TABLE IF NOT EXISTS verification_repair_queue (
            source_user TEXT NOT NULL, service TEXT NOT NULL, finding_key TEXT NOT NULL,
            category TEXT NOT NULL, item_id TEXT, state TEXT NOT NULL,
            detail TEXT NOT NULL, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
            resolved_at TEXT, resolution_reason TEXT, matched TEXT, PRIMARY KEY(source_user,service,finding_key))""")
        queue_cols = {r[1] for r in conn.execute("PRAGMA table_info(verification_repair_queue)")}
        for column in ("resolution_reason", "matched"):
            if column not in queue_cols:
                conn.execute(f"ALTER TABLE verification_repair_queue ADD COLUMN {column} TEXT")
        # Every verified DMS message looks up its own open findings by item (split_mail.resolve_findings), inside
        # the write lock: without this a 67,000-row scan, 83 ms each (account 3, 15 Nov 2026); with it 0.02 ms.
        conn.execute("CREATE INDEX IF NOT EXISTS ix_vrq_item ON verification_repair_queue"
                     "(source_user, service, category, item_id)")
        # The services the account's own runs migrated (allow_services). Empty = never recorded = every service.
        conn.execute("CREATE TABLE IF NOT EXISTS verification_repair_scope (service TEXT PRIMARY KEY)")
        import known_issues
        known_issues.ensure(conn)


_ID = None


def _blocking_ids(result) -> set | None:
    """Which queued rows a complete check's errors keep open: None when an error names no file or message
    (it could be about anything, so nothing may close), else the ids the errors and unverified rows name.
    One over-large Sheet (a documented exception) kept every other stale row of suchanaadhikari@ open for
    good, because ANY error blocked the close (account 3, 8 Nov 2026)."""
    global _ID
    if _ID is None:
        import re
        _ID = re.compile(r"(?=[A-Za-z_-]*\d)[A-Za-z0-9_-]{16,}")
    ids: set = set()
    for e in result.get("errors") or []:
        found = _ID.findall(str(e))
        if not found:
            return None
        ids.update(found)
    for u in result.get("unverified") or []:
        if isinstance(u, dict):
            ids.update(x for x in (u.get("source"), u.get("target")) if x)
    return ids


def unread_in(result) -> set | None:
    """The ids that a whole check could not read. None: it was not a whole one, or a shared drive or a to-do list could not
    be read, which hides what lies in it."""
    if result.get("sampled") or result.get("itemScope") or not (result.get("checked") or result.get("emptySource")) or any(
            str(e).startswith(("what lies in the shared drive", "task list ")) for e in result.get("errors") or ()):
        return None
    return _blocking_ids(result)


def enqueue_findings(db, user, per):
    """Durable item list, without truncating findings to the UI's 25 examples.

    This list schedules inspection; only fresh verification can authorize a
    supported target repair. The existing account admission prevents overlap.

    What the person changed themselves (account_in_use.set_apart) is kept beside it, closed, for the reason THEIRS, and what
    somebody called fine for the reason FINE, also when they said so while this check was running. `matched`: the last whole
    check before a finding, which the next one goes by; "false" from a check that could tell nothing apart.
    """
    if not hasattr(db, "write"):
        return 0
    import known_issues
    from account_in_use import FINE
    ensure(db)
    count, now = 0, utc_now()
    with db.write() as conn:
        for service, result in per.items():
            seen, goes_by = set(), result.get("matched")
            began = ((result.get("provenance") or {}).get("serviceStartedAt") or "9999")[:19]
            for category in ("differences", "missing", "duplicates", "notCopied", "errors"):
                for item in result.get(category) or []:
                    detail, key = _keyed(category, item)
                    seen.add(key)
                    # A duplicate names no source -- only the target copy (and the one it duplicates). Without
                    # an id here a duplicate row could never be tied to its file or its quarantine.
                    iid = (item.get("source") or item.get("id") or item.get("item")
                           or item.get("target")) if isinstance(item, dict) else None
                    conn.execute("""INSERT INTO verification_repair_queue
                        (source_user,service,finding_key,category,item_id,state,detail,first_seen,last_seen,issue,issue_version,matched)
                        VALUES(?,?,?,?,?,'QUEUED',?,?,?,?,?,?)
                        ON CONFLICT(source_user,service,finding_key) DO UPDATE SET
                        last_seen=excluded.last_seen,issue=excluded.issue,issue_version=excluded.issue_version,
                        matched=CASE WHEN verification_repair_queue.state IN ('RESOLVED','OUT_OF_SCOPE')
                                          OR verification_repair_queue.matched='false' THEN excluded.matched
                                     ELSE verification_repair_queue.matched END,
                        state=CASE WHEN verification_repair_queue.state IN ('RESOLVED','OUT_OF_SCOPE') THEN 'QUEUED'
                                   ELSE verification_repair_queue.state END,resolved_at=NULL,resolution_reason=NULL
                        WHERE NOT (verification_repair_queue.resolution_reason IS ? AND verification_repair_queue.resolved_at>=?)""",
                        (user, service, key, category, iid, detail, now, now,
                         known_issues.classify(service, item if category != "notCopied" else {"notCopied": item}),
                         known_issues.CLASSIFIER_VERSION, "false" if goes_by is None else goes_by.get(detail), FINE, began))
                    count += 1
            _keep_theirs(conn, user, service, result, seen, now)
            if result.get("sourceCoverage"):
                # The source listing is exhaustive even when the comparison samples: an unmapped
                # source item it no longer names is copied or gone. Only a complete, error-free
                # check closed these, and the backlog's sampled checks never are one (ward1@: two
                # messages held open for days, 7 Nov 2026).
                gone = [r for r in conn.execute(
                    "SELECT source_user,service,finding_key,item_id,issue FROM verification_repair_queue "
            "WHERE source_user=? AND service=? AND " + ACTIVE_QUEUE_SQL + " AND category='notCopied' "
                    "AND detail LIKE '%UNMAPPED_SOURCE%'", (user, service)).fetchall()
                    if r["finding_key"] not in seen]
                _resolve(conn, gone, now)
            blocked = _blocking_ids(result)
            if not result.get("itemScope") and not result.get("sampled") and blocked is not None and (
                    result.get("checked", 0) > 0 or result.get("emptySource")):
                gone = [r for r in conn.execute(
                    "SELECT source_user,service,finding_key,item_id,issue,last_seen FROM verification_repair_queue "
                    "WHERE source_user=? AND service=? AND " + ACTIVE_QUEUE_SQL, (user, service)).fetchall()
                    if r["finding_key"] not in seen and r["item_id"] not in blocked
                    and (not (result.get("provenance") or {}).get("serviceStartedAt")
                         or r["last_seen"] < result["provenance"]["serviceStartedAt"])]
                _resolve(conn, gone, now)
    reconcile_out_of_scope(db)
    return count


def _keyed(category, item) -> tuple[str, str]:
    detail = json.dumps(item, sort_keys=True, default=str)
    return detail, hashlib.sha256((category + ":" + detail).encode()).hexdigest()


def _keep_theirs(conn, user, service, result, seen, now):
    """What the person changed themselves, and what somebody called fine, as a closed row each; what reads otherwise by now
    is so no longer. A finding that turned out to be either is closed without a word of a repair."""
    from account_in_use import FINE, THEIRS
    kept, ids = set(seen), set()
    for bucket, why in (("theirs", THEIRS), ("fine", FINE)):
        for category, items in (result.get(bucket) or {}).items():
            for item in items:
                detail, key = _keyed(category, item)
                kept.add(key)
                ids.add(item["source"])
                conn.execute("INSERT INTO verification_repair_queue (source_user,service,finding_key,category,item_id,state,detail,"
                             "first_seen,last_seen,resolved_at,resolution_reason) VALUES(?,?,?,?,?,'RESOLVED',?,?,?,?,?) "
                             "ON CONFLICT(source_user,service,finding_key) DO UPDATE SET state='RESOLVED',last_seen=excluded.last_seen,"
                             "resolved_at=excluded.resolved_at,resolution_reason=excluded.resolution_reason",
                             (user, service, key, category, item["source"], detail, now, now, now, why))
    rows = [r for r in conn.execute(
        "SELECT source_user,service,finding_key,item_id,resolution_reason IN (?,?) AS closed FROM verification_repair_queue "
        "WHERE source_user=? AND service=? AND category IN ('differences','missing') AND (closed OR " + ACTIVE_QUEUE_SQL + ")",
        (THEIRS, FINE, user, service)).fetchall() if r["finding_key"] not in kept]
    _resolve(conn, [r for r in rows if not r["closed"] and r["item_id"] in ids], now, log=False)
    unread = unread_in(result)
    if unread is not None:
        _resolve(conn, [r for r in rows if r["closed"] and r["item_id"] not in unread], now, log=False)


def leave_as_it_is(db, findings) -> None:
    """Somebody looked at these differences of the verdict (parity_gate.assess) and says the new account is fine as it is. A
    check leaves them out from now on while they read the same. One of a file that was edited in the old account too holds
    until that one is edited again: the version there now counts as seen."""
    from account_in_use import FINE, settled
    now = utc_now()
    with db.write() as conn:
        conn.executemany("UPDATE verification_repair_queue SET state='RESOLVED',resolved_at=?,resolution_reason=? "
                         "WHERE source_user=? AND service=? AND finding_key=?",
                         [(now, FINE, f["user"], f["service"], f["key"]) for f in findings])
    for f in findings:
        note = f["kind"] == "drive.edit_not_carried" and db.get_audit(f["user"], f["item"], "file_edited_twice")
        if note:
            db.source_time_seen(f["user"], f["item"], "file", note["modified_time"] or note["timestamp"])
            settled(db, f["user"], f["item"])


def _resolve(conn, rows, now, log=True):
    import known_issues
    if log:
        known_issues.log_resolved(conn, rows, now)
    for row in rows:
        conn.execute("UPDATE verification_repair_queue SET state='RESOLVED',resolved_at=? "
                     ",resolution_reason=NULL WHERE source_user=? AND service=? AND finding_key=?",
                     (now, row["source_user"], row["service"], row["finding_key"]))


def reconcile_mapped(db, user) -> int:
    """Close every open not-copied row whose item has a mapping now: copied since, by a repair, a
    re-walk or a later run. A mapping is the evidence; no Google read is needed (info@'s 137 messages
    delivered on 7 Nov 2026 stayed open because only a complete, unsampled check closed rows)."""
    ensure(db)
    with db.write() as conn:
        rows = conn.execute("SELECT source_user,service,finding_key,item_id,issue,detail FROM "
                            "verification_repair_queue WHERE source_user=? AND " + ACTIVE_QUEUE_SQL + " "
                            "AND category='notCopied' AND item_id IS NOT NULL", (user,)).fetchall()
        done = []
        for r in rows:
            try:
                kind = (json.loads(r["detail"]) or {}).get("type")
            except (ValueError, AttributeError):
                kind = None
            if kind == "external_access":
                kind = "file"
            if kind and db.get_target_id(user, r["item_id"], kind):
                done.append(r)
        _resolve(conn, done, utc_now())
    return len(done)


def _named_file(detail) -> str | None:
    """The Drive file a 'source changed' or comment-read finding is about: the change record's id, or the
    file a 404 names."""
    import re
    text = str(detail or "")
    m = re.search(r'"id"\s*:\s*"([A-Za-z0-9_-]{16,})"', text.replace('\\"', '"')) or \
        re.search(r"File not found: ([A-Za-z0-9_-]{16,})", text) or re.search(r"/files/([A-Za-z0-9_-]{16,})/", text)
    return m.group(1) if m else None


def reconcile_target_copies(auth, db, settings, user) -> int:
    """Retire queued 'no destination mapping' Drive rows that were never source files: our own TARGET copies,
    shared back to the source user by the server-side copy (owner in the target domain), and files gone from
    the source. The manifest used to list them (migration_acceptance.inventory) and nothing could ever map
    them -- 14 for environment@, 243 for it.department@ (account 3, 8 Nov 2026). Evidence is one read-only
    files.get per row; a read that fails for any other reason leaves the row open."""
    ensure(db)
    rows = []
    for r in db.conn.execute("SELECT source_user,service,finding_key,item_id,issue,detail FROM "
                             "verification_repair_queue WHERE source_user=? AND " + ACTIVE_QUEUE_SQL + " AND issue IN "
                             "('drive.unmapped_source','drive.source_changed','drive.comments_unreadable')", (user,)):
        fid = r["item_id"] or _named_file(r["detail"])
        if fid:
            rows.append((r, fid))
    if not rows:
        return 0
    target = (getattr(settings, "target_domain", "") or "").lower()
    if not target:
        return 0
    import shared_drives
    inside = shared_drives.Inside(auth, db, settings, user)
    done = []
    for r, fid in rows:
        try:
            f = inside(fid).source_drive(user).files().get(
                fileId=fid, supportsAllDrives=True, fields="id,trashed,owners(emailAddress)").execute()
        except Exception as exc:      # noqa: BLE001 - only a definite "not there" retires a row
            if getattr(getattr(exc, "resp", None), "status", None) == 404:
                done.append(r)
            continue
        owners = [(o.get("emailAddress") or "").lower() for o in f.get("owners") or []]
        if f.get("trashed") or any(o.endswith("@" + target) for o in owners):
            done.append(r)
    if done:
        with db.write() as conn:
            _resolve(conn, done, utc_now())
    return len(done)


def reconcile_owed_to_dms(db, user) -> int:
    """Close not-copied mail rows whose message the ledger records as owed to Google's DMS (deferred, no
    Drive link). That mail is not missing -- it is the DMS's to move, and the check says so as a note. 4,188
    such rows (noreply@ 4,034) were queued as "unmapped" before the verifier learned the difference, and made
    up two thirds of account 3's queue (8 Nov 2026)."""
    from config import DEFERRED_TO_DMS
    ensure(db)
    rows = db.conn.execute(
        "SELECT q.source_user,q.service,q.finding_key,q.item_id,q.issue FROM verification_repair_queue q "
        "WHERE q.source_user=? AND q.service='gmail' AND q.category='notCopied' AND " + ACTIVE_QUEUE_SQL + " "
        "AND EXISTS (SELECT 1 FROM audit_log a WHERE a.source_user=q.source_user AND a.item_id=q.item_id "
        "AND a.item_type='message' AND a.status=?)", (user, DEFERRED_TO_DMS)).fetchall()
    if rows:
        with db.write() as conn:
            _resolve(conn, rows, utc_now())
    return len(rows)


def reconcile_ledger(db) -> int:
    """Every user's rows that the ledger alone can close (mapped since, owed to the DMS) -- no Google read.
    Run by the dispatcher each pass, so stale rows close without waiting for that user's next check."""
    ensure(db)
    users = [r[0] for r in db.conn.execute(
        "SELECT DISTINCT source_user FROM verification_repair_queue WHERE " + ACTIVE_QUEUE_SQL + " AND category='notCopied'")]
    return sum(reconcile_mapped(db, u) + reconcile_owed_to_dms(db, u) for u in users)


def queued_repairable(db, user) -> dict:
    """Open not-copied items of a kind with an automatic fix, by service, as the repair reads them.
    The migration's own acceptance check writes these (a pre-copy manifest item with no mapping);
    the backlog's fresh check never lists them, so its handlers never saw them and the promised
    re-walk never ran (it.department@: 243 files, 7 Nov 2026). Every handler they reach skips an item
    that is mapped, so a stale row costs a lookup, never a second copy."""
    import known_issues
    automatic = {i[0] for i in known_issues.ISSUES if i[6]}
    out: dict[str, list] = {}
    for r in db.conn.execute("SELECT service, issue, detail FROM verification_repair_queue WHERE "
                             "source_user=? AND " + ACTIVE_QUEUE_SQL + " AND category='notCopied'", (user,)):
        if r["issue"] not in automatic:
            continue
        try:
            item = json.loads(r["detail"])
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("id"):
            out.setdefault(r["service"], []).append(item)
    return out


def only_accepted(conn, user: str) -> bool:
    """Every open finding of this user is a kind the gate counts as matching (parity_gate.ACCEPTED_KINDS): a repair
    has nothing it may change. Started anyway, it wrote nothing, read INCOMPLETE and was checked again a minute
    later, two checks each time the findings changed (infinexcreation.com, 26 Dec 2026, lesson 134)."""
    import parity_gate
    try:
        kinds = {r[0] for r in conn.execute("SELECT issue FROM verification_repair_queue WHERE source_user=? AND "
                                            + ACTIVE_QUEUE_SQL, (user,))}
    except sqlite3.Error:
        return False
    # A file edited in the old Workspace after its copy: the next catch-up copies it (lesson 144), or a person chooses.
    return bool(kinds) and kinds <= parity_gate.ACCEPTED_KINDS | parity_gate.CATCH_UP_KINDS | {"drive.edit_not_carried"}


DEPLOY_FLAG = os.getenv("BITPORT_DEPLOY_FLAG", os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                            "logs", "deploy_pending"))
DEPLOY_FLAG_MAX_AGE = 6 * 3600


def deploy_pending() -> bool:
    """A deploy is waiting for the box to be idle (the deploy script touches this file while it waits and
    removes it when done). The backlog dispatcher starts nothing new, and a running backlog job takes no
    new user, while it exists -- batches left no idle minute for hours, so no deploy could land (oversight
    watch_box_busy, account 3, 8 Nov 2026). A flag older than six hours is a deploy that died: ignored."""
    try:
        return time.time() - os.path.getmtime(DEPLOY_FLAG) < DEPLOY_FLAG_MAX_AGE
    except OSError:
        return False


def allow_services(db, services) -> None:
    """A real run records what it migrated, so the backlog repairs only that: after Drive-only runs on dharan
    (account 7, 23 Nov 2026) it re-verified every service and engine-copied 9,785 messages the DMS owned."""
    ensure(db)
    with db.write() as conn:
        conn.executemany("INSERT OR IGNORE INTO verification_repair_scope VALUES(?)", [(s,) for s in services])
    reopen_in_scope(db)
    reconcile_out_of_scope(db)


def allowed_services(db) -> set | None:
    try:
        got = {r[0] for r in db.conn.execute("SELECT service FROM verification_repair_scope")}
    except Exception:
        return None
    return got or None


def _out_of_scope_reason(service: str) -> str:
    if service == "gmail":
        return "OUT_OF_SCOPE: this account's migration did not include Gmail; mail is handled by Google's DMS."
    return f"OUT_OF_SCOPE: this account's recorded migration scope did not include {service}."


def reconcile_out_of_scope(db) -> int:
    """Close findings for services absent from the account's recorded migration scope.

    The mailbox on a Drive-only account is moved by Google's DMS; a verification
    backlog must not turn it into engine work or leave its findings open forever.
    """
    ensure(db)
    allowed = allowed_services(db)
    if allowed is None:
        return 0
    out_of_scope = allowed | {"directory"}
    now = utc_now()
    with db.write() as conn:
        rows = conn.execute(
            "SELECT source_user,service,finding_key FROM verification_repair_queue WHERE "
            + ACTIVE_QUEUE_SQL).fetchall()
        closed = 0
        for row in rows:
            if row["service"] in out_of_scope:
                continue
            closed += conn.execute(
                "UPDATE verification_repair_queue SET state='OUT_OF_SCOPE',resolved_at=?,resolution_reason=? "
                "WHERE source_user=? AND service=? AND finding_key=? AND " + ACTIVE_QUEUE_SQL,
                (now, _out_of_scope_reason(row["service"]), row["source_user"], row["service"],
                 row["finding_key"])).rowcount
    return closed


def reopen_in_scope(db) -> int:
    """Requeue rows if a later migration adds their service back into scope."""
    allowed = allowed_services(db)
    if allowed is None:
        return 0
    reopen = allowed | {"directory"}
    with db.write() as conn:
        count = 0
        for service in reopen:
            count += conn.execute(
                "UPDATE verification_repair_queue SET state='QUEUED',resolved_at=NULL,resolution_reason=NULL "
                "WHERE service=? AND state='OUT_OF_SCOPE'", (service,)).rowcount
    return count


def services_to_check(db, user, services) -> tuple:
    """The services a backlog repair re-reads for this user: those not IDENTICAL on their last check, never
    checked, or with an open queue row. it.department@'s findings were all Drive, yet each repair re-read
    its whole mailbox first (account 3: Gmail is a third of all verify time, 54 h of 165)."""
    ensure(db)
    reconcile_out_of_scope(db)
    last = {r["service"]: r["verdict"] for r in db.conn.execute(
        "SELECT service, verdict FROM user_verification WHERE source_user=?", (user,))}
    queued = {r[0] for r in db.conn.execute(
        "SELECT DISTINCT service FROM verification_repair_queue WHERE source_user=? AND " + ACTIVE_QUEUE_SQL,
        (user,))}
    allowed = allowed_services(db)
    out = tuple(s for s in services if (s in queued or last.get(s) != "IDENTICAL")
                and (allowed is None or s in allowed or s == "directory"))
    if "chat" in out:
        # Not part of this user's migration: the check retires it rather than re-reading it (verify_sample).
        import verify_sample
        from types import SimpleNamespace
        if not verify_sample.chat_in_scope(db, SimpleNamespace(migrate_chat=None), user):
            out = tuple(s for s in out if s != "chat")
    return out


def enable(db, operator: bool = False):
    """Switch automatic repairs on. An automatic caller (a migration pass, a repair job, a run's
    follow-on) never overrides an operator's pause -- each pass used to switch them back on, so a
    pause lasted until the next pass and the repair loop started the moment the run stopped
    (account 3, 9 Nov 2026). Only the operator's own switch (`operator=True`) resumes them; an
    account nobody has set yet is switched on, as before."""
    ensure(db)
    with db.write() as conn:
        row = conn.execute("SELECT enabled FROM verification_repair_policy WHERE id=1").fetchone()
        if row is not None and not row[0] and not operator:
            return
        conn.execute("INSERT OR REPLACE INTO verification_repair_policy VALUES(1,1)")


def pause(db):
    ensure(db)
    with db.write() as conn:
        conn.execute("INSERT OR REPLACE INTO verification_repair_policy VALUES(1,0)")


def enabled(db):
    try:
        row = db.conn.execute("SELECT enabled FROM verification_repair_policy WHERE id=1").fetchone()
        return bool(row and row[0])
    except Exception:
        return False


REPAIR_CAPABILITY_VERSION = 19   # 19: a shortcut to the copy that stayed as it was when its file went to a colleague (lesson 295)
                                 # 18: an event's copy that says something else, a task in another list, who manages a calendar (244, 235, 239),
                                 #     a contact with its labels, star and photo, a to-do list's name and order (265)
                                 # 17: a share given another role or end date, the Form copied along with a backup (lessons 230, 232)
                                 # 16: a cell's own link stays one when the cell repair rewrites its Sheet (lesson 223)
                                 # 15: the answer Sheet of a relinked Form, and any Sheet with a link in a cell (lesson 219)
                                 # 14: a re-imported Doc's spacing and table layout (lesson 213)
                                 # 13: the cell repair keeps an imported Sheet's padding and its time; one rewrite a release (151)
                                 # 12: a re-imported Sheet's merges, frozen rows and cell formats (lesson 149)
# Bump it in the same commit that teaches a repair a new fix: a finding already tried waits for this number,
# not for the code, so without a bump the new fix never reaches it (lesson 150: "unchanged findings already handled").


def _newly_supported(rows):
    # Bump only for families this release can inspect or repair. A terminal
    # fingerprint is attempted once per capability version, never every tick.
    for row in rows:
        service = row.get("service")
        if service == "drive" and any(c.get("key") in ("drive.permissions", "drive.externalSharing")
                and c.get("status") == "NOT_VERIFIED" for c in (row.get("checks") or [])):
            return True
        if service in ("tasks", "contacts", "drive", "calendar", "directory") and (row.get("differences") or row.get("duplicates")):
            return True
        if service == "gmail" and (row.get("differences") or row.get("notCopied")):
            return True
        if any(_read_again(e) for e in row.get("errors", [])):
            return True
    return False


def _read_again(error) -> bool:
    """A read the check could not make, and may make the second time."""
    return status_of(error) == 400 or "cannotDownloadAbusiveFile" in str(error) or "Invalid range" in str(error)


RUN_METADATA = frozenset({"verifiedAt", "provenance", "cache"})


def fingerprint(rows):
    # Wall-clock timestamps must not turn the same unresolved difference into
    # an infinite repair loop. Include finding details, counts and sample scope.
    # provenance (a fresh runId and startedAt) and cache (per-run reuse counters) describe the check, not
    # the finding: kept in, every check re-keyed the same difference and the dispatcher re-verified those
    # users every ~3 minutes, forever (a. -> b., 17 Nov 2026).
    stable = [{k: v for k, v in r.items() if k not in RUN_METADATA} for r in rows]
    stable.sort(key=lambda r: r.get("service", ""))
    # Revisit an old terminal no-op only when a newly implemented repair can
    # apply. Unsupported content findings retain their old keys and do not
    # trigger another full-mailbox verification just because code was upgraded.
    payload = {"repairCapabilities": REPAIR_CAPABILITY_VERSION, "services": stable} if _newly_supported(stable) else stable
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def due_users(db):
    reconcile_out_of_scope(db)
    if not enabled(db):
        return []
    grouped = {}
    allowed = allowed_services(db)
    left = {r["source_email"] for r in db.all_identities() if r["entity_type"] == "left"}      # nobody can open their account
    off = not_there(db.conn)      # nor this service of it: it is checked again once it is there
    for row in db.user_verifications():
        if row["user"] in left or (row["user"], row.get("service")) in off:
            continue
        if allowed is None or row.get("service") in allowed or row.get("service") == "directory":
            grouped.setdefault(row["user"], []).append(row)
    due = []
    for user, rows in grouped.items():
        if not any(r["verdict"] in ("DIFFERENCES", "INCOMPLETE") for r in rows):
            continue
        # A --scope-to-findings repair keys only the services with findings (_key(db, user, per)); keyed over all
        # rows alone, that never matched, and c04 was re-verified every minute for hours (P3.7 run 14).
        keys = (fingerprint(rows),
                fingerprint([r for r in rows if r["verdict"] in ("DIFFERENCES", "INCOMPLETE")]))
        handled = False
        for key in keys:
            prior = db.conn.execute("SELECT state,owner_pid FROM verification_repairs "
                                    "WHERE source_user=? AND fingerprint=?", (user, key)).fetchone()
            if prior and (prior["state"] not in ("RUNNING", "INTERRUPTED") or
                          (prior["state"] == "RUNNING" and _alive(prior["owner_pid"]))):
                handled = True
        if handled:
            continue
        due.append(user)
    try:
        due += [u for u, s in db.conn.execute("SELECT DISTINCT source_user, service FROM verification_repair_queue "
                                              "WHERE state='RECHECK_REQUIRED'") if (u, s) not in off]
    except Exception:
        pass
    return sorted(set(due) - left)


def reconcile_stopped_verification(db):
    """Close abandoned verification bookkeeping, never stop or restart work.

    The caller must establish global job idleness. A disabled policy and dead
    owners are both required; ordinary in-process repairs remain untouched.
    """
    if enabled(db):
        return 0
    try:
        rows = db.conn.execute("SELECT source_user,fingerprint,owner_pid,started_at FROM verification_repairs "
                               "WHERE state='RUNNING'").fetchall()
    except Exception:
        return 0
    if any(_alive(r["owner_pid"]) for r in rows):
        return 0
    changed = 0
    with db.write() as conn:
        for row in rows:
            summary = json.dumps({"user": row["source_user"], "state": "INTERRUPTED",
                                  "reason": "Operator stopped verification; owner process no longer exists. No tenant writes performed by reconciliation."})
            cursor = conn.execute("UPDATE verification_repairs SET state='INTERRUPTED',owner_pid=NULL,finished_at=?,summary=? "
                                  "WHERE source_user=? AND fingerprint=? AND state='RUNNING' AND owner_pid IS ?",
                                  (utc_now(), summary, row["source_user"], row["fingerprint"], row["owner_pid"]))
            if cursor.rowcount:
                # Match the callback's timestamp exactly; never close a
                # different repair simply because it also looks old.
                conn.execute("UPDATE repair_runs SET finished_at=?,summary=?,error='interrupted' "
                             "WHERE started_at=? AND finished_at IS NULL", (utc_now(), summary, row["started_at"]))
                changed += 1
    return changed


def _key(db, user, services=None):
    return fingerprint([r for r in db.user_verifications() if r["user"] == user
                        and (services is None or r["service"] in services)])


def _claim(db, user, key, requested=False):
    """`requested`: an operator asked for this repair by name (the One-to-one page), so the automatic pause is no bar."""
    with db.write() as conn:
        policy = conn.execute("SELECT enabled FROM verification_repair_policy WHERE id=1").fetchone()
        if (not policy or not policy[0]) and not requested:
            return False
        prior = conn.execute("SELECT state,owner_pid,summary FROM verification_repairs "
                             "WHERE source_user=? AND fingerprint=?", (user, key)).fetchone()
        if requested and prior and prior["state"] != "RUNNING" and (
                prior["state"] == "VERIFIED" or '"leftToPerson": true' in (prior["summary"] or "")):
            prior = None      # it was right after that one, or that one held back for this person: an operator's own request does not
        if prior and (prior["state"] not in ("RUNNING", "INTERRUPTED") or
                      (prior["state"] == "RUNNING" and _alive(prior["owner_pid"]))):
            return False
        conn.execute("INSERT OR REPLACE INTO verification_repairs "
                     "(source_user,fingerprint,state,owner_pid,started_at) VALUES(?,?,'RUNNING',?,?)",
                     (user, key, os.getpid(), utc_now()))
    return True


def _finish(db, user, keys, state, summary):
    with db.write() as conn:
        for key in set(keys):
            conn.execute("INSERT INTO verification_repairs "
                         "(source_user,fingerprint,state,owner_pid,started_at,finished_at,summary) "
                         "VALUES(?,?,?,NULL,?,?,?) ON CONFLICT(source_user,fingerprint) DO UPDATE SET "
                         "state=excluded.state,owner_pid=NULL,finished_at=excluded.finished_at,summary=excluded.summary",
                         (user, key, state, utc_now(), utc_now(), summary))
        try:
            services = json.loads(summary).get("services", [])
        except (TypeError, ValueError):
            services = []
        if services:
            queue_state = ("RECHECK_REQUIRED" if json.loads(summary).get("checkLimit") else "RESOLVED") if state == "VERIFIED" else state
            marks = ",".join("?" for _ in services)
            if queue_state == "RESOLVED":
                import known_issues
                known_issues.log_resolved(conn, conn.execute(
                    "SELECT source_user,service,finding_key,item_id,issue FROM verification_repair_queue "
                    f"WHERE source_user=? AND {ACTIVE_QUEUE_SQL} AND service IN ({marks})",
                    (user, *services)).fetchall(), utc_now())
            conn.execute("UPDATE verification_repair_queue SET state=?,resolved_at=? WHERE source_user=? "
                         "AND " + ACTIVE_QUEUE_SQL + " AND service IN (" + marks + ")",
                         (queue_state, utc_now() if queue_state == "RESOLVED" else None, user, *services))


def scoped_repair(auth, db, settings, user, per, progress=print):
    """No tenant-wide run_all: every called write path is explicitly user scoped."""
    import repair
    import retry_failed
    st = copy.copy(settings)
    st.verify_on_complete = False
    st.tally_on_complete = False
    st.unasked = getattr(settings, "unasked", True)      # finding_repairs.repair_drive: an edit made in the new Workspace stays
    # A repair following a verification never switches into a source-mutating
    # move, including the legacy same-id mapping heuristic in Drive retry.
    moved = st.transfer_mode == "move" or db.conn.execute(
        "SELECT 1 FROM id_mapping WHERE source_user=? AND type IN ('file','folder','shortcut') "
        "AND source_id=target_id LIMIT 1", (user,)).fetchone()
    out = {}
    if moved:
        return {"blocked": "Moved items need operator review; automatic repair preserves the source."}
    # A copy migration may have needed a source write scope for staging.
    # Repair handlers receive a newly minted read-only source context instead.
    if not getattr(st, "source_read_only", False):
        from auth import AuthManager
        st.source_read_only = True
        st.transfer_mode = "download_upload"
        if auth is not None:
            if not isinstance(auth, AuthManager):
                return {"blocked": "A dedicated read-only source context is required for repair"}
            auth = AuthManager(st)
    import finding_repairs
    if "directory" in per:
        out["directory"] = finding_repairs.repair_directory(auth, db, st, user, per["directory"], apply=True)
    if "calendar" in per:
        out["calendar_scope"] = finding_repairs.repair_calendar(auth, db, st, user, per["calendar"], apply=True)
    if "tasks" in per:
        out["tasks"] = finding_repairs.repair_tasks(auth, db, st, user, per["tasks"], apply=True)
    if "drive" in per:
        out["drive_findings"] = finding_repairs.repair_drive(auth, db, st, user, per["drive"], apply=True)
        if (((per["drive"].get("sharing") or {}).get("external") or {}).get("items")
                or any(i.get("scope") == "external-original-access"
                       for i in per["drive"].get("differences", []))
                or any("visible source parent has no mapped target folder" in str(e).lower()
                       for e in per["drive"].get("errors", []))
                or any("retained fallback has other grants" in str(e).lower()
                       for e in per["drive"].get("errors", []))):
            import external_access
            out["external_access"] = external_access.repair(auth, db, st, user, per["drive"])
    read_errors = [e for result in per.values() for e in result.get("errors", [])
                   if _read_again(e)]
    if read_errors:
        out["read_retry"] = {"candidates": len(read_errors),
            "services": [service for service, result in per.items()
                         if any(_read_again(e) for e in result.get("errors", []))], "scope": "bounded fresh reads; no source writes"}
    if "contacts" in per:
        out["contacts"] = repair.retry_failed_contact_names(auth, db, st, apply=True, users={user})
    try:
        out["recopy_gone"] = finding_repairs.recopy_gone_items(auth, db, st, user, per)
    except Exception as exc:      # noqa: BLE001 - one repair failing must not stop the rest
        out["recopy_gone"] = {"errors": [str(exc)]}
    types = (("message", "draft") if "gmail" in per else ()) + (("event",) if "calendar" in per else ())
    if types:
        out["failed_items"] = retry_failed.retry(auth, db, st, apply=True, users={user}, item_types=types)
    if any(repair.repairable_mail_item(i) for i in (per.get("gmail") or {}).get("notCopied", [])):
        out["missing_mail"] = repair.repair_verified_missing_mail(
            auth, db, st, {"users": {user: per}}, apply=True)
    out["gmail_labels"] = repair.repair_verified_gmail_labels(
        auth, db, st, {"users": {user: per}}, apply=True)
    if (per.get("gmail") or {}).get("duplicates"):
        # The DMS's second Trash copy of a trashed email (operator, 9 Dec 2026: delete permanently).
        import trash_duplicates
        out["trash_duplicates"] = trash_duplicates.purge(auth, db, st, user, per["gmail"]["duplicates"])
    if any(i.get("type") == "draft" and i.get("status") == "UNMAPPED_SOURCE"
           for i in (per.get("gmail") or {}).get("notCopied", [])):
        import draft_recovery
        out["missing_drafts"] = draft_recovery.recover(auth, db, st, user, per["gmail"], progress)
    drive = per.get("drive") or {}
    if any(any(d.startswith(OLD_LINKS_INSIDE) for d in item.get("diffs", []))
           for item in drive.get("differences", [])):
        out["native_links"] = repair.repair_verified_native_links(
            auth, db, st, {"users": {user: per}}, apply=True)
    if (any(i.get("type") in ("file", "folder", "shortcut") for i in drive.get("notCopied", []))
            or user in repair.unresolved_shortcut_users(db)):
        out["drive_retry"] = repair.retry_drive_stragglers(auth, db, st, apply=True, users=[user])
    if ((out.get("native_links") or {}).get("changed")
            or any("modified time" in d for i in drive.get("differences", []) for d in i.get("diffs", []))):
        out["modified_times"] = repair.fix_modified_times(auth, db, st, apply=True, workers=1, users={user})
    return out



def affected_services(out):
    """Conservative invalidation: recheck writes, attempted repairs and failed reads only."""
    affected=set((out.get("read_retry") or {}).get("services",[]))
    for service, keys in {
        "gmail":("gmail_labels","missing_mail","missing_drafts","recopy_gone"), "drive":("drive_findings","native_links","drive_retry","modified_times","external_access"),
        "calendar":("calendar_scope",), "contacts":("contacts","recopy_gone"), "tasks":("tasks","recopy_gone"), "directory":("directory",)}.items():
        for key in keys:
            row=out.get(key) or {}
            if any(row.get(n) for n in ("candidates","attempted","changed","verified","drifted","errors")):
                affected.add(service)
    failed=out.get("failed_items") or {}
    if failed.get("messages") or failed.get("drafts"):affected.add("gmail")
    if failed.get("events"):affected.add("calendar")
    return affected

def finished_user(auth, db, settings, user, per, limit, retry, progress=print, requested=False):
    import verify_sample as V
    initial = {"users": {user: per}}
    V.save_user_results(db, initial)
    if not enabled(db) and not requested:
        progress(f"repair: {user} paused by operator; verification findings saved, no repair started")
        return None
    closed = reconcile_mapped(db, user)
    if closed:
        progress(f"repair: {user} {closed} queued item(s) are mapped now; closed")
    try:
        retired = reconcile_target_copies(auth, db, settings, user)
        if retired:
            progress(f"repair: {user} {retired} queued file(s) were our own target copies or gone from the "
                     f"source, not files owed a copy; closed")
    except Exception as exc:      # noqa: BLE001 - reading owners is advice; the repair goes on without it
        progress(f"repair: {user} could not check who owns the queued files: {type(exc).__name__}")
    queued = queued_repairable(db, user)
    verdict, _ = V.verdict_of(initial["users"], tuple(per))
    if verdict == "IDENTICAL" and not queued and not (requested and any(r.get("theirs") for r in per.values())):
        return None
    if not requested and only_accepted(db.conn, user):
        # The rule the background dispatcher has had since lesson 134; the repair inside a check did not: ten in four
        # days for rohanbhandari@infinexcreation.com, 4 to 8 minutes each, that changed nothing (lesson 215).
        progress(f"repair: {user} has only accepted differences left; nothing to repair")
        return None
    # What the handlers read: this check's findings plus the queue's open not-copied items. The
    # saved results stay this check's own.
    work = copy.deepcopy(per)
    import account_in_use
    theirs = False
    if requested:
        settings = copy.copy(settings)
        settings.unasked = False
        for r in work.values():      # what they changed themselves goes back too: that is what was asked for
            own = r.get("theirs") or {"differences": [], "missing": []}
            r["differences"] += own["differences"]
            r["missing"] += [i for i in own["missing"] if "error" not in i]
            r["errors"] += [i["error"] for i in own["missing"] if "error" in i]
    else:
        row = db.conn.execute("SELECT target_email FROM identity_map WHERE source_email=?", (user,)).fetchone()
        theirs = bool(row and row[0]) and account_in_use.in_use(auth, db, user, row[0])
    if theirs:
        settings, work = account_in_use.careful(settings), account_in_use.only_never_arrived(work)
    for service, items in queued.items():
        if service not in work:
            continue
        have = {i.get("id") for i in work[service].get("notCopied", []) if isinstance(i, dict)}
        work[service].setdefault("notCopied", []).extend(i for i in items if i.get("id") not in have)
    ensure(db)
    if not enabled(db) and not requested:
        progress(f"repair: {user} paused during inspection; no repair started")
        return None
    key = _key(db, user, per)
    if not _claim(db, user, key, requested=requested):
        progress(f"repair: {user} unchanged findings already handled; see repair history")
        return None
    if not enabled(db) and not requested:
        _finish(db, user, [key], "INTERRUPTED", json.dumps({"user": user, "services": [],
                  "reason": "Repair policy paused before execution; no target repair started"}))
        progress(f"repair: {user} paused before execution; no repair started")
        return None
    run_id = db.repair_started()
    progress(f"repair: {user} started; scope=one-user")
    try:
        out = scoped_repair(auth, db, settings, user, work, progress)
        attempts = ((out.get("contacts") or {}).get("candidates", 0)
                    + sum((out.get("failed_items") or {}).get(k, 0) for k in ("messages", "events", "drafts"))
                    + (out.get("gmail_labels") or {}).get("candidates", 0)
                    + (out.get("missing_mail") or {}).get("attempted", 0)
                    + (out.get("missing_drafts") or {}).get("attempted", 0)
                    + (out.get("native_links") or {}).get("candidates", 0)
                    + (out.get("drive_retry") or {}).get("attempted", 0)
                    + (out.get("modified_times") or {}).get("drifted", 0)
                    + (out.get("tasks") or {}).get("candidates", 0)
                    + (out.get("drive_findings") or {}).get("candidates", 0)
                    + (out.get("external_access") or {}).get("candidates", 0)
                    + (out.get("read_retry") or {}).get("candidates", 0)
                    + (out.get("calendar_scope") or {}).get("candidates", 0)
                    + (out.get("directory") or {}).get("candidates", 0)
                    # What recopy_gone copied again (a deleted contact, task list, draft): left out, the repair that
                    # put them back read "no supported repair applies", rechecked nothing, and its own writes made
                    # the check stale (err:contacts.missing_on_target, err:tasks.list_missing; VM, 28 Nov 2026).
                    + (out.get("recopy_gone") or {}).get("candidates", 0))
        if not attempts:
            errors = [str(e) for value in out.values() if isinstance(value, dict)
                      for e in value.get("errors", [])]
            state = "ERROR" if errors else "NEEDS_ATTENTION"
            reason = ("Repair inspection failed: " + "; ".join(errors[:3]) if errors
                      else out.get("blocked") or (theirs and "This person already works in the new account, so what "
                                                  "differs there may be their own change. Nothing was put back; "
                                                  "A check on the One-to-one page with its repair box ticked still does.")
                      or "No supported repair applies to these fresh findings.")
            summary = json.dumps({"user": user, "services": list(per), "state": state, "repairs": out,
                                  "reason": reason, "leftToPerson": theirs}, default=str)
            _finish(db, user, [key], state, summary)
            db.repair_finished(run_id, summary, reason if errors else "")
            progress(f"repair: {user} {state}; {reason}")
            return None
        affected = set((out.get("read_retry") or {}).get("services", []))
        if (out.get("directory") or {}).get("candidates"):
            affected.add("directory")
        failed = out.get("failed_items") or {}
        if any((out.get(k) or {}).get("candidates", 0) or (out.get(k) or {}).get("attempted", 0)
               for k in ("gmail_labels", "missing_mail", "missing_drafts")) or failed.get("messages") or failed.get("drafts"):
            affected.add("gmail")
        if failed.get("events") or (out.get("calendar_scope") or {}).get("candidates"):
            affected.add("calendar")
        if (out.get("contacts") or {}).get("candidates"):
            affected.add("contacts")
        if (out.get("tasks") or {}).get("changed") or (out.get("tasks") or {}).get("verified"):
            affected.add("tasks")
        for name in (out.get("recopy_gone") or {}).get("recopied", []):
            affected.add("gmail" if name == "drafts" else name)
        if ((out.get("drive_findings") or {}).get("changed")
                or (out.get("external_access") or {}).get("changed")
                or (out.get("external_access") or {}).get("verified")
                or (out.get("drive_findings") or {}).get("verified")
                or (out.get("native_links") or {}).get("changed")
                or (out.get("drive_retry") or {}).get("attempted")
                or (out.get("modified_times") or {}).get("drifted")):
            affected.add("drive")
        recheck = tuple(service for service in per if service in affected)
        progress(f"repair: {user} finished; rechecking affected services: {', '.join(recheck) or 'none; no supported write occurred'}")
        partial = (V.run(auth, db, settings, [user], recheck, retry,
                        lambda m: progress(f"repair-check: {m}"), limit)
                   if recheck else {"users": {user: {}}, "evidence": []})
        if user not in partial.get("users", {}):
            # The recheck took no user: a deploy is waiting (VERIFY_YIELD_TO_DEPLOY). The repairs stand; the check
            # of them is owed. INTERRUPTED lets the next batch claim this user again -- it was an ERROR, from a
            # KeyError here (ward15@, 8 Nov 2026).
            summary = (f"{user}: repairs applied; the recheck of {', '.join(recheck)} was deferred because a "
                       f"deploy was waiting -- the next batch rechecks")
            _finish(db, user, [key], "INTERRUPTED", summary)
            db.repair_finished(run_id, summary)
            progress(f"repair: {user} recheck deferred: a deploy is waiting; the next batch rechecks")
            return None
        # Untouched services keep their original database timestamps. This
        # avoids another mailbox read for a Tasks/Drive-only correction.
        combined = copy.deepcopy(per)
        updated = partial["users"][user]
        combined.update(updated)
        for service, key_name in (("drive", "drive_findings"), ("drive", "external_access"), ("tasks", "tasks"), ("calendar", "calendar_scope"), ("directory", "directory")):
            errors = (out.get(key_name) or {}).get("errors", [])
            if errors and service in combined:
                combined[service]["errors"].extend("Repair remains incomplete: " + str(e) for e in errors)
                updated[service] = combined[service]
        if updated:
            V.save_user_results(db, {"users": {user: updated}})
        verdict, reasons = V.verdict_of({user: combined}, tuple(per))
        fresh = {**partial, "users": {user: combined}, "verdict": verdict, "reasons": reasons,
                 "recheckedServices": list(recheck)}
        final_key = _key(db, user, per)
        state = "VERIFIED" if fresh["verdict"] == "IDENTICAL" else "NEEDS_ATTENTION"
        summary = json.dumps({"user": user, "services": list(per), "state": state, "repairs": out,
                              "checkLimit": limit, "recheckedServices": list(recheck),
                              "verdict": fresh["verdict"], "reasons": fresh["reasons"],
                              "leftToPerson": theirs}, default=str)
        # A recheck can discover a NEW repair family (e.g. recovering a reset
        # mailbox exposes TRASH labels). It was never attempted by this run.
        # Claim only the input fingerprint unless the final check passed;
        # otherwise the bounded scheduler must be able to handle the new one.
        _finish(db, user, [key, final_key] if state == "VERIFIED" else [key], state, summary)
        db.repair_finished(run_id, summary)
        progress(f"repair: {user} {state}; verdict={fresh['verdict']}")
        return fresh
    except Exception as exc:
        summary = f"{user}: {type(exc).__name__}: {str(exc)[:500]}"
        _finish(db, user, [key, _key(db, user, per)], "ERROR", summary)
        db.repair_finished(run_id, summary, summary)
        progress(f"repair: {summary}; recorded for review")
        return None
    except BaseException:
        summary = f"{user}: repair interrupted; recorded work is resumable"
        _finish(db, user, [key, _key(db, user, per)], "INTERRUPTED", summary)
        db.repair_finished(run_id, summary, "interrupted")
        raise
