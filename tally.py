"""
tally.py -- count both tenants and compare them, the way the ledger cannot.

The ledger records what the engine believes it did. A migration that wrote
SUCCESS rows and no files would look perfect in it, so a report that judges
fidelity from the ledger alone is judging the engine's opinion of itself. This
asks the tenants. It does two things:

  1. COUNT, for every mapped user, what each side holds: Drive files and
     folders, mail, calendar events, contacts and tasks. Cheap enough to run on
     everyone.
  2. SPOT-CHECK, for a sample of users, what counting cannot see: byte-level
     checksums, preserved modified times, and whether sharing survived -- both
     grants that went missing and grants that should not exist. These reuse
     verify.py and acl_audit.py, whose checks were written from real failures.
     They are heavy, so they run on a sample and are labelled as one.

Rules learned the hard way, which the code below keeps:

  * Items the engine SKIPPED on purpose (too large, unexportable) are not
    missing; they are subtracted from what is expected, so a correct run is not
    marked down for a decision it made.
  * A user whose target account does not exist or is not licensed has nothing
    on the target. That is a definitive zero, and it counts AGAINST parity --
    dropping those users would let a run that never moved 99 mailboxes score
    perfectly. Any other error (a timeout) is UNKNOWN, excluded, and listed.
  * Gmail is counted with messages.list(includeSpamTrash=True), never
    getProfile().messagesTotal: the latter excludes Spam and Trash, which the
    migration copies, so it made every correct migration look short.
  * Parity is capped at 1. A target that holds MORE than expected (a welcome
    email, a calendar the user made themselves) is not a fault to report as a
    surplus of fidelity.
"""
from __future__ import annotations

import json
import random
import re
import threading
from concurrent import futures
from datetime import datetime, timezone

import user_signin
from config import DEFERRED_TO_DMS, HANDED_OVER

SERVICES = ("drive_files", "drive_folders", "mail", "calendar", "contacts", "tasks")
LABEL = {"drive_files": "Drive files", "drive_folders": "Drive folders", "mail": "Emails",
         "calendar": "Calendar events", "contacts": "Contacts", "tasks": "Tasks"}
# audit_log item_type -> the service whose count it explains
SKIP_TYPE = {"file": "drive_files", "shortcut": "drive_files", "folder": "drive_folders", "message": "mail",
             "event": "calendar", "contact": "contacts", "task": "tasks"}
# A target with no usable account: nothing can be there.
ABSENT = re.compile(r"invalid_grant|Invalid email or User ID|Mail service not enabled|"
                    r"Active session is invalid|unauthorized_client.*disabled", re.I)


def classify(error: str) -> str:
    """'absent' (a definitive zero) or 'unknown' (say nothing about it)."""
    return "absent" if ABSENT.search(error or "") else "unknown"


# ---------------------------------------------------------------------------
# Counting -- each takes a service and returns a number. Small and separate so
# every one can be exercised without a tenant.
# ---------------------------------------------------------------------------
_COMPARED = ("name", "mimeType", "size", "md5Checksum", "modifiedTime")


def _next_page(response: dict, token: str | None, seen: set[str], operation: str) -> str | None:
    """Return the next token, stopping an API that repeats a page forever."""
    next_token = response.get("nextPageToken")
    if not next_token:
        return None
    if next_token == token or next_token in seen:
        raise RuntimeError(f"{operation} repeated a page token")
    seen.add(next_token)
    return next_token


def count_drive(drive, settings, iter_items=None, keep: dict | None = None) -> tuple[int, int]:
    """(files, folders) under the same rule the engine enumerates by: the same
    query, so 'an item' means the same thing on both sides. `keep` collects each
    item by id, so the same listing can also be compared item by item."""
    from config import FOLDER_MIME
    if iter_items is None:
        from discovery import iter_all_drive_items as iter_items
    files = folders = 0
    for item in iter_items(drive, settings):
        if keep is not None:
            keep[item["id"]] = {k: item.get(k) for k in _COMPARED}
        if item.get("mimeType") == FOLDER_MIME:
            folders += 1
        else:
            files += 1
    return files, folders


def compare_drive(src: dict, tgt: dict, mapping: dict, examples: int = 10) -> dict:
    """Every mapped Drive item against its copy: name, and for a file its size,
    checksum and modifiedTime to the second. Counts say the totals agree; this
    says each item does. Nothing extra is fetched -- both sides were already
    listed to count them. A folder is judged by name only: adding its children
    moves its modifiedTime, and a native file has no size or checksum to compare."""
    from config import FOLDER_MIME
    out = {"compared": 0, "matched": 0, "differ": 0, "missingOnTarget": 0, "examples": []}
    for sid, s in src.items():
        tid = mapping.get(sid)
        if not tid:
            continue          # never migrated: the counts already say so
        out["compared"] += 1
        t = tgt.get(tid)
        if t is None:
            out["missingOnTarget"] += 1
            if len(out["examples"]) < examples:
                out["examples"].append({"name": s.get("name"), "id": sid, "why": "missing on target"})
            continue
        diffs = [] if s.get("name") == t.get("name") else ["name"]
        if s.get("mimeType") != FOLDER_MIME:
            # Size and checksum only for a file with bytes: a native Doc/Sheet
            # reports its storage as size, which legitimately differs between a
            # file and its copy (live: 1024 vs 1053 on identical documents).
            if s.get("md5Checksum"):
                for f in ("size", "md5Checksum"):
                    if s.get(f) != t.get(f):
                        diffs.append(f)
            if (s.get("modifiedTime") or "")[:19] != (t.get("modifiedTime") or "")[:19]:
                diffs.append("modifiedTime")
        if diffs:
            out["differ"] += 1
            if len(out["examples"]) < examples:
                out["examples"].append({"name": s.get("name"), "id": sid, "why": ", ".join(diffs)})
        else:
            out["matched"] += 1
    return out


# Google puts two welcome messages in every new account, the source's included, and the
# migration copies the source's: a target always held 2 more and every user read DIFFERS.
# Google also mails the admin when a tenant gets its first Cloud project -- which
# Bitport's own setup creates -- so a target read +1 (live: 486 against 485 on
# t.sarafgloabalexim.com, and gorkhatweed's +1 on s.). Left out on both sides, as above.
# Google's mail import also mails its report to the target admin who ran it ("Data Import Tool: Email Report",
# infinexcreation.com, 26 Dec 2026, lesson 117). Exact sender, and a subject where the sender mails other things too;
# the verifier reads the same list (verify_sample._google_own).
GOOGLE_OWN_MAIL = (("mail-noreply@google.com", ""),
                   ("notify-noreply@google.com", "Google Cloud Organization is now available"),
                   ("workspace-noreply@google.com", "Data Import Tool: Email Report"))
NOT_GOOGLE_WELCOME = " ".join(f"-from:{sender}" if not subject else f'-(from:{sender} subject:"{subject}")'
                              for sender, subject in GOOGLE_OWN_MAIL)


def count_mail(gmail, retry=lambda f: f, keep: set | None = None, window: dict | None = None) -> int:
    total, token, seen = 0, None, set()
    while True:
        resp = retry(lambda t=token: gmail.users().messages().list(
            userId="me", maxResults=500, pageToken=t, includeSpamTrash=True,
            q=__import__("scope_filter").gmail_query(NOT_GOOGLE_WELCOME, window or {}),
            fields="messages/id,nextPageToken").execute())()
        total += len(resp.get("messages", []))
        if keep is not None:
            keep.update(m["id"] for m in resp.get("messages", []))
        token = _next_page(resp, token, seen, "Gmail message count")
        if not token:
            return total


def list_drafts(gmail, retry=lambda f: f) -> dict[str, str]:
    """draft id -> its message id. Drafts are recorded by DRAFT id (gmail_engine), and
    their messages also show in the message list, so mail is compared without them and
    drafts as drafts."""
    out, token, seen = {}, None, set()
    while True:
        resp = retry(lambda t=token: gmail.users().drafts().list(
            userId="me", maxResults=500, pageToken=t, includeSpamTrash=True,
            fields="drafts(id,message/id),nextPageToken").execute())()
        out.update({d["id"]: (d.get("message") or {}).get("id") for d in resp.get("drafts", [])})
        token = _next_page(resp, token, seen, "Gmail draft inventory")
        if not token:
            return out


def count_calendar(cal, retry=lambda f: f, keep: set | None = None, window: dict | None = None) -> int:
    # singleEvents=False, as the engine lists: a recurring meeting is one event.
    total, token, seen = 0, None, set()
    while True:
        resp = retry(lambda t=token: cal.events().list(
            calendarId="primary", maxResults=250, singleEvents=False, showDeleted=False,
            pageToken=t, fields="items(id),nextPageToken",
            **__import__("scope_filter").calendar_kwargs(window or {})).execute())()
        total += len(resp.get("items", []))
        if keep is not None:
            keep.update(e["id"] for e in resp.get("items", []))
        token = _next_page(resp, token, seen, "Calendar event count")
        if not token:
            return total


def count_contacts(people, retry=lambda f: f, keep: set | None = None) -> int:
    total, token, seen = 0, None, set()
    while True:
        resp = retry(lambda t=token: people.people().connections().list(
            resourceName="people/me", pageSize=200, pageToken=t, personFields="metadata").execute())()
        total += len(resp.get("connections", []))
        if keep is not None:
            keep.update(c["resourceName"] for c in resp.get("connections", []))
        token = _next_page(resp, token, seen, "Contacts count")
        if not token:
            return total


def count_tasks(tasks, retry=lambda f: f, keep: set | None = None) -> int:
    total, ltok, seen_lists = 0, None, set()
    while True:
        lists = retry(lambda t=ltok: tasks.tasklists().list(maxResults=100, pageToken=t).execute())()
        for tl in lists.get("items", []):
            tok, seen_tasks = None, set()
            while True:
                resp = retry(lambda t=tok, i=tl["id"]: tasks.tasks().list(
                    tasklist=i, maxResults=100, pageToken=t, showCompleted=True, showHidden=True,
                    showDeleted=False, showAssigned=True).execute())()
                total += len(resp.get("items", []))
                if keep is not None:
                    keep.update(x["id"] for x in resp.get("items", []))
                tok = _next_page(resp, tok, seen_tasks, "Task count")
                if not tok:
                    break
        ltok = _next_page(lists, ltok, seen_lists, "Task-list inventory")
        if not ltok:
            return total


def _window(settings) -> dict:
    import sqlite3
    import scope_filter
    try:
        conn = sqlite3.connect(f"file:{settings.db_path}?mode=ro", uri=True)
        try:
            return scope_filter.load(conn)
        finally:
            conn.close()
    except Exception:      # noqa: BLE001 - no ledger: no window
        return {}


def count_side(auth, settings, side: str, user: str, retry=lambda f: f,
               keep: dict | None = None, ids: dict | None = None, mail_user: str | None = None) -> dict:
    """Every service's count for one user on one side. A service that errors is
    recorded as an error, not as zero. `keep` collects the Drive items listed; `ids`
    the ids of every other service's items ({service: set}, plus drafts), so each can
    be checked one by one against the ledger (compare_ids)."""
    pick = (lambda name: getattr(auth, f"{side}_{name}"))
    out: dict = {"counts": {}, "errors": {}}

    def go(names, fn):
        try:
            res = fn()
            for n, v in zip(names, res if isinstance(res, tuple) else (res,)):
                out["counts"][n] = v
        except Exception as exc:      # noqa: BLE001 - recorded per service, never fatal
            for n in names:
                out["errors"][n] = f"{type(exc).__name__}: {str(exc)[:160]}"

    go(("drive_files", "drive_folders"), lambda: count_drive(pick("drive")(user), settings,
                                                             keep=keep))
    kept = (lambda svc: None) if ids is None else (lambda svc: ids.setdefault(svc, set()))
    window = _window(settings)      # the account's date window: counted on both sides exactly as the run copied
    go(("mail",), lambda: count_mail(pick("gmail")(mail_user or user), retry, kept("mail"), window))
    go(("calendar",), lambda: count_calendar(pick("calendar")(user), retry, kept("calendar"), window))
    go(("contacts",), lambda: count_contacts(pick("people")(user), retry, kept("contacts")))
    go(("tasks",), lambda: count_tasks(pick("tasks")(user), retry, kept("tasks")))
    if ids is not None:
        try:
            ids["drafts"] = list_drafts(pick("gmail")(mail_user or user), retry)
        except Exception as exc:      # noqa: BLE001 - drafts then go unchecked, mail still is
            out["errors"]["drafts"] = f"{type(exc).__name__}: {str(exc)[:160]}"
            log.debug("drafts could not be listed", exc_info=True)
    return out


# Which ledger type each service's items are recorded under, and how a source id
# becomes its ledger key (an event is keyed by its calendar too -- calendar_engine).
ITEM_TYPES = {"mail": ("message",), "drafts": ("draft",), "calendar": ("event",),
              "contacts": ("contact",), "tasks": ("task",)}


def compare_ids(src: set, tgt: set, mapping: dict, skipped: set = frozenset(),
                key=lambda i: (i,), examples: int = 5) -> dict:
    """Every source item against the ledger and the target, one by one: matched (its
    copy is there), notMigrated (no copy was ever made, and it was not a recorded
    skip), missingOnTarget (a copy was recorded and is gone), extraOnTarget (on the
    target, put there by nothing in the ledger). Counts can agree while items do not --
    one missing and one extra still count equal."""
    out = {"compared": 0, "matched": 0, "notMigrated": 0, "missingOnTarget": 0,
           "extraOnTarget": 0, "examples": []}
    for sid in src:
        if sid in skipped:
            continue
        out["compared"] += 1
        tid = next((mapping[k] for k in key(sid) if k in mapping), None)
        if tid is None:
            out["notMigrated"] += 1
            why = "never copied"
        elif tid not in tgt:
            out["missingOnTarget"] += 1
            why = "copied, now missing on the target"
        else:
            out["matched"] += 1
            continue
        if len(out["examples"]) < examples:
            out["examples"].append({"id": sid, "why": why})
    out["extraOnTarget"] = len(tgt - set(mapping.values()))
    return out


# ---------------------------------------------------------------------------
# Aggregation -- pure, and where the mistakes would be.
# ---------------------------------------------------------------------------
def aggregate(rows: list[dict]) -> dict:
    """rows: one per mapped user -- {user, target_user, source, target, skipped}
    where source/target are {counts, errors} and skipped is {service: n}."""
    services: dict[str, dict] = {s: {"source": 0, "target": 0, "skipped": 0, "expected": 0,
                                     "usersCompared": 0, "usersAbsent": 0, "usersUnknown": 0}
                                 for s in SERVICES}
    worst: list[dict] = []
    unreachable: list[str] = []
    unknown: list[dict] = []
    for r in rows:
        for svc in SERVICES:
            s = services[svc]
            if svc in r["source"]["errors"]:
                s["usersUnknown"] += 1
                unknown.append({"user": r["user"], "service": svc, "side": "source",
                                "error": r["source"]["errors"][svc]})
                continue
            src = r["source"]["counts"].get(svc)
            if src is None:
                continue
            if svc in r["target"]["errors"]:
                if classify(r["target"]["errors"][svc]) == "absent":
                    tgt, s["usersAbsent"] = 0, s["usersAbsent"] + 1
                    if r["user"] not in unreachable:
                        unreachable.append(r["user"])
                else:
                    s["usersUnknown"] += 1
                    unknown.append({"user": r["user"], "service": svc, "side": "target",
                                    "error": r["target"]["errors"][svc]})
                    continue
            else:
                tgt = r["target"]["counts"].get(svc)
                if tgt is None:
                    continue
            skipped = min(src, (r.get("skipped") or {}).get(svc, 0))
            # A MOVED file left the source for the target: the source no longer counts
            # it, the target does, and it is owed all the same.
            expected = (src - skipped + (r.get("moved") or {}).get(svc, 0)
                        + (r.get("carried") or {}).get(svc, 0)
                        - min(src, (r.get("explained") or {}).get(svc, 0)))
            s["source"] += src
            s["target"] += tgt
            s["skipped"] += skipped
            s["expected"] += expected
            s["usersCompared"] += 1
            if expected - tgt > 0:
                worst.append({"user": r["user"], "service": svc, "source": src, "skipped": skipped,
                              "expected": expected, "target": tgt, "missing": expected - tgt})
    for s in services.values():
        s["parity"] = min(1.0, s["target"] / s["expected"]) if s["expected"] > 0 else None
        s["surplus"] = max(0, s["target"] - s["expected"])
    measured = [s["parity"] for s in services.values() if s["parity"] is not None]
    worst.sort(key=lambda w: -w["missing"])
    return {
        "services": services,
        # The number the benchmark reads: the WORST service, because a perfect
        # Drive does not excuse missing mail.
        "countParity": min(measured) if measured else None,
        "usersTallied": len(rows), "usersUnreachable": sorted(unreachable),
        "usersUnknown": unknown[:50], "worst": worst[:25],
    }


def aggregate_deep(results: list[dict]) -> dict:
    """results: one per sampled user -- {user, acl: {...audit_user...},
    checks: [{name, ok, detail, source_value, target_value}]}. Anything a user's
    checks could not answer stays None: unknown, not perfect."""
    out = {"users": len(results), "aclFidelity": None, "extraGrants": None, "missingFiles": None,
           "checksumFailures": None, "checksumSampled": 0, "timestampsPreserved": None}
    grants = [r["acl"] for r in results if r.get("acl")]
    if grants:
        src = sum(a.get("grants_source", 0) for a in grants)
        out["aclFidelity"] = (sum(a.get("grants_matched", 0) for a in grants) / src) if src else None
        out["extraGrants"] = sum(a.get("extra_grants", 0) for a in grants)
        out["missingFiles"] = sum(a.get("missing_files", 0) for a in grants)
    sampled = mismatched = checked_ts = lost_ts = 0
    have_cs = have_ts = False
    for r in results:
        for c in r.get("checks") or []:
            if c["name"] == "drive.checksum_sample" and isinstance(c.get("source_value"), int):
                have_cs = True
                sampled += c["source_value"]
                mismatched += int(c.get("target_value") or 0)
                checked_ts += min(20, c["source_value"])
            elif c["name"] == "drive.modified_time":
                have_ts = True
                m = re.match(r"(\d+) file", c.get("detail") or "")
                lost_ts += int(m.group(1)) if m else (0 if c["ok"] else 1)
    if have_cs:
        out["checksumFailures"], out["checksumSampled"] = mismatched, sampled
    if have_ts and checked_ts:
        out["timestampsPreserved"] = max(0.0, 1 - lost_ts / checked_ts)
    return out


def combine(counts: dict, deep: dict | None, *, method_note: str = "") -> dict:
    """The fidelity payload a report reads (see run_report._fidelity)."""
    deep = deep or {}
    return {
        "method": "tally", "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "note": method_note,
        "countParity": counts["countParity"], "services": counts["services"],
        "users": {"tallied": counts["usersTallied"], "unreachable": counts["usersUnreachable"],
                  "unknown": counts["usersUnknown"], "worst": counts["worst"]},
        "sample": {"users": deep.get("users", 0), "checksumSampled": deep.get("checksumSampled", 0)},
        "checksumFailures": deep.get("checksumFailures"), "aclFidelity": deep.get("aclFidelity"),
        "extraGrants": deep.get("extraGrants"), "missingFiles": deep.get("missingFiles"),
        "timestampsPreserved": deep.get("timestampsPreserved"),
    }


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------
def skipped_by_user(conn) -> dict[str, dict[str, int]]:
    """Deliberate skips per user and service, from the ledger. Non-SUCCESS rows
    are never pruned, so this survives audit retention."""
    out: dict[str, dict[str, int]] = {}
    # Not DEFERRED_TO_DMS: mail left for the DMS is owed, not declined. Subtracting
    # it would let a split run that never reached the DMS score mail parity 100%.
    # Not SKIPPED_IS_DRAFT either: a draft is skipped as a MESSAGE because it is
    # recreated as a draft, and both tenants count it among their messages. Live,
    # george's 4 drafts were on the target and subtracted from what it expected, so
    # an exact mailbox read "4 more on the target".
    # Not SKIPPED_OTHER_ORG_SHARED_DRIVE: another organisation's file, never in the user's
    # own count. Live, dharan.gov.np pilot: livestock@'s 4 took its 14 files down to 10.
    # Nor an outdated copy (HANDED_OVER): a colleague's by now, and still in this user's new Drive (carried_in).
    for r in conn.execute("SELECT source_user, item_type, COUNT(*) n FROM audit_log "
                          "WHERE status LIKE 'SKIPPED%' AND status NOT IN "
                          "(?, ?, 'SKIPPED_IS_DRAFT', 'SKIPPED_OTHER_ORG_SHARED_DRIVE') "
                          "GROUP BY 1, 2", (DEFERRED_TO_DMS, HANDED_OVER)):
        svc = SKIP_TYPE.get(r["item_type"])
        if svc:
            mine = out.setdefault(r["source_user"], {})
            mine[svc] = mine.get(svc, 0) + r["n"]
    return out


def moved_by_user(conn, user: str | None = None) -> dict[str, dict[str, int]]:
    """Files moved, not copied, per user (drive_engine._sync_move): one id on both sides."""
    one = " AND source_user = ?" if user else ""
    return {r["source_user"]: {"drive_files": r["n"]} for r in conn.execute(
        "SELECT source_user, COUNT(*) n FROM id_mapping WHERE type='file' "
        f"AND source_id = target_id{one} GROUP BY 1", (user,) if user else ())}


def run(settings, db, auth, *, users: list[str] | None = None, sample_users: int = 5, samples: int = 25,
        workers: int = 4, deep: bool = True, progress=print, count_fn=count_side,
        verify_fn=None, audit_fn=None, retry=lambda f: f, rng=random) -> dict:
    """Tally every mapped user (or `users`), spot-check a sample, store and return
    the fidelity payload."""
    pairs = [(r["source_email"], r["target_email"]) for r in db.all_identities() if r["entity_type"] == "user"]
    if users:
        want = {u.lower() for u in users}
        pairs = [p for p in pairs if p[0].lower() in want]
    skipped = skipped_by_user(db.conn)
    moved = moved_by_user(db.conn)
    dups = source_duplicates(db)
    mail_to = db.mail_overrides()      # a person whose mail goes to its own account (User map)
    rows, lock, done = [], threading.Lock(), [0]

    def one(pair):
        src_user, tgt_user = pair
        row = {"user": src_user, "target_user": tgt_user, "skipped": skipped.get(src_user, {}),
               "moved": moved.get(src_user, {}),
               "explained": {"mail": dups.get(src_user, 0)},
               "source": count_fn(auth, settings, "source", src_user, retry),
               "target": count_fn(auth, settings, "target", tgt_user, retry,
                                  **({"mail_user": mail_to[src_user]} if src_user in mail_to else {}))}
        with lock:
            rows.append(row)
            done[0] += 1
            if done[0] % 10 == 0 or done[0] == len(pairs):
                progress(f"tally: [{done[0]}/{len(pairs)}] users counted")

    def tracked_one(pair):
        import metrics
        configured = max(1, workers)
        metrics.METRICS.worker_started(configured)
        try:
            return one(pair)
        finally:
            metrics.METRICS.worker_finished()

    with futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        list(pool.map(tracked_one, pairs))
    counts = aggregate(sorted(rows, key=lambda r: r["user"]))

    deep_agg = None
    if deep and sample_users > 0:
        # Sample users who are DONE (one mid-migration is missing files by
        # design, and would read as a fidelity failure) and whose Drive was
        # counted on both sides (no account = nothing to compare; it already
        # counts against parity). A missing Tasks scope must not disqualify
        # anyone, so only Drive is required here.
        done = {r["source_email"] for r in db.all_identities("DONE")}
        reach = [r for r in rows if r["user"] in done and "drive_files" in r["source"]["counts"]
                 and "drive_files" in r["target"]["counts"]]
        chosen = rng.sample(reach, min(sample_users, len(reach)))
        results = []
        if verify_fn is None:
            import verify as _v
            verify_fn = lambda a, d, s, su, tu, n: _v.verify_user(a, d, s, su, tu, n)   # noqa: E731
        if audit_fn is None:
            import acl_audit as _a
            audit_fn = lambda a, d, s, su, tu: _a.audit_user(a, d, s, su, tu)            # noqa: E731
        for i, r in enumerate(chosen, 1):
            progress(f"tally: spot-checking {r['user']} ({i}/{len(chosen)})")
            item = {"user": r["user"], "acl": None, "checks": []}
            try:
                item["checks"] = [c.__dict__ if hasattr(c, "__dict__") else c
                                  for c in verify_fn(auth, db, settings, r["user"], r["target_user"], samples).checks]
            except Exception as exc:      # noqa: BLE001 - one user's failure leaves that check unknown
                progress(f"tally: byte/timestamp check failed for {r['user']}: {exc}")
            try:
                item["acl"] = audit_fn(auth, db, settings, r["user"], r["target_user"])
            except Exception as exc:      # noqa: BLE001
                progress(f"tally: sharing audit failed for {r['user']}: {exc}")
            results.append(item)
        deep_agg = aggregate_deep(results)

    payload = combine(counts, deep_agg,
                      method_note=(f"counts for {len(pairs)} user(s); spot-checks on a sample of "
                                   f"{deep_agg['users'] if deep_agg else 0}"))
    db.record_fidelity(payload)
    return payload



# ---------------------------------------------------------------------------
# Per-user tally -- runs automatically as each user's migration finishes
# (main.migrate_user, gated by settings.tally_on_complete), and on demand from
# the Tally page. Reuses count_side/aggregate above, scoped to one pair, and
# does NOT touch run_fidelity: that stays the whole-tenant number `main.py
# tally` writes for the report's fidelity section. Persisted instead in its
# own table, one row per user (db.save_user_tally / db.user_tallies).
# ---------------------------------------------------------------------------
import logging

log = logging.getLogger("tally")


def source_duplicates(db) -> dict[str, int]:
    """{source user: messages repeating another's Message-ID} from the newest mailbox count check that found them
    (mail_completion's SOURCE_DUPLICATES): Google's import keeps one of each, so the target holds that many fewer
    and the mailbox is still whole. 7 users read 1-2 short here while identical one to one (a. -> b., 13 Dec 2026)."""
    import re
    latest: dict[str, int] = {}
    seen: set = set()
    try:
        for (report,) in db.conn.execute("SELECT report FROM mail_count_checks ORDER BY checked_at DESC"):
            for u in json.loads(report).get("users") or []:
                who = u.get("source") or ""
                if not who or who in seen:
                    continue
                seen.add(who)
                if u.get("verdict") == "SOURCE_DUPLICATES":
                    d = u.get("duplicates")
                    if d is None:               # reports from before the field: the note names it
                        m = re.match(r"(\d+) source message", u.get("note") or "")
                        d = int(m.group(1)) if m else 0
                    if d:
                        latest[who] = int(d)
    except Exception:      # noqa: BLE001 - no table or an unreadable report: nothing explained
        return {}
    return latest


def tally_user(auth, settings, db, source_user: str, target_user: str,
               retry=lambda f: f) -> dict:
    """Count one user's items on both tenants and roll them up to a single row's worth of
    services/parity -- the same counting and aggregation `run()` uses for the whole
    tenant, aggregate() just given a list of one."""
    skipped = skipped_by_user(db.conn).get(source_user, {})
    src_items: dict = {}
    tgt_items: dict = {}
    src_ids: dict = {}
    tgt_ids: dict = {}
    row = {"user": source_user, "target_user": target_user, "skipped": skipped,
           "moved": moved_by_user(db.conn, source_user).get(source_user, {}),
           "explained": {"mail": source_duplicates(db).get(source_user, 0)},
           "source": count_side(auth, settings, "source", source_user, retry, keep=src_items,
                                ids=src_ids),
           "target": count_side(auth, settings, "target", target_user, retry, keep=tgt_items,
                                ids=tgt_ids)}
    counted = "drive_files" in row["source"]["counts"]      # somebody who keeps nothing of their own too (lesson 296)
    if counted:
        row["carried"] = carried_in(db, source_user, src_items, tgt_items)
    payload = aggregate([row])
    if counted:
        payload["carriedIn"] = row["carried"]
        payload["driveItems"] = compare_drive(
            src_items, tgt_items, db.mapped_ids(source_user, ("file", "folder")))
    payload["items"] = compare_services(db, source_user, src_ids, tgt_ids,
                                         row["source"]["errors"], row["target"]["errors"])
    return payload


def carried_in(db, source_user: str, owned: dict, there: dict | None = None) -> dict[str, int]:
    """Copies of files the user does not own -- shared INTO them by someone outside the
    source (drive_engine._walk_shared_with_me), which no other run carries. They land in
    the user's Drive by design, so the target holds them beyond the user's own files.
    Live, dharan.gov.np pilot: 9 such copies (owned by personal Gmail accounts) read as
    "more on the target than the source". A moved file (same id both sides) is not one. Nor an outdated copy that its person
    binned: the new owner has the current one (HANDED_OVER)."""
    outdated = {r[0] for r in db.conn.execute("SELECT item_id FROM audit_log WHERE source_user=? AND status=?",
                                              (source_user, HANDED_OVER))}
    # An item copied into a shared drive is mapped under the user who copied it (a. -> b., 13 Dec 2026: info@, organizer of
    # 10 shared drives, "expected" 416 files for its 216): it lands in that shared drive, never in the user's own Drive.
    drives = {r[0] for r in db.conn.execute("SELECT target_id FROM id_mapping WHERE type='shared_drive'")}
    parent = dict(db.conn.execute("SELECT target_id, parent_target_id FROM id_mapping WHERE source_user=? "
                                  "AND type IN ('file','folder','shortcut')", (source_user,)).fetchall())

    def in_shared_drive(tid) -> bool:
        seen = set()
        while tid and tid not in seen:
            if tid in drives:
                return True
            seen.add(tid)
            tid = parent.get(tid)
        return False
    out = {}
    for svc, kinds in (("drive_files", ("file", "shortcut")), ("drive_folders", ("folder",))):      # as count_drive counts them
        out[svc] = sum(1 for sid, tid in db.mapped_ids(source_user, kinds).items()
                       if sid not in owned and sid != tid and (sid not in outdated or tid in (there or ()))
                       and not in_shared_drive(parent.get(tid)))
    out["drive_files"] += len(db.own_shortcuts() & set(there or ()))
    return out


def compare_services(db, source_user: str, src_ids: dict, tgt_ids: dict,
                     source_errors: dict | None = None, target_errors: dict | None = None) -> dict:
    """compare_ids for every service both sides could list. A recorded skip is not a
    miss; a draft's message is not compared as mail (drafts are, as drafts)."""
    rows = db.conn.execute(
        "SELECT item_id FROM audit_log WHERE source_user=? AND status LIKE 'SKIPPED%'",
        (source_user,)).fetchall()
    skipped = {r[0] for r in rows}
    draft_errors = {}
    if (source_errors or {}).get("drafts"):
        draft_errors["source"] = (source_errors or {})["drafts"]
    if (target_errors or {}).get("drafts"):
        draft_errors["target"] = (target_errors or {})["drafts"]
    src_draft_msgs = set((src_ids.get("drafts") or {}).values())
    tgt_draft_msgs = set((tgt_ids.get("drafts") or {}).values())
    out = {}
    if draft_errors:
        out["drafts"] = {"incomplete": True, "errors": draft_errors}
    for svc, types in ITEM_TYPES.items():
        if svc not in src_ids or svc not in tgt_ids:
            continue
        src, tgt = set(src_ids[svc]), set(tgt_ids[svc])
        if svc == "mail":
            src, tgt = src - src_draft_msgs, tgt - tgt_draft_msgs
        mapping = db.mapped_ids(source_user, types)
        key = ((lambda i, u=source_user: (f"primary::{i}", f"{u}::{i}"))
               if svc == "calendar" else (lambda i: (i,)))
        out[svc] = compare_ids(src, tgt, mapping, skipped, key)
    return out


def tally_user_and_save(auth, db, settings, source_user: str, target_user: str,
                        retry=lambda f: f) -> dict | None:
    """Tally one user and record it. Returns the payload, or None when it could not be run --
    never raises: it runs on the heels of a migration worker (main.migrate_user's completion
    hook) and a failed tally must not become a failed migration."""
    try:
        payload = tally_user(auth, settings, db, source_user, target_user, retry)
        db.save_user_tally(source_user, target_user, payload.get("countParity"), payload)
        log.info("[%s] tallied: parity %s", source_user, payload.get("countParity"))
        return payload
    except Exception:      # noqa: BLE001
        log.exception("[%s] tally could not be run", source_user)
        return None


def main(argv: list[str] | None = None) -> int:
    """Per-user tally, standalone: `python tally.py --account-id 3 --user tom@source...`.
    Not the whole-tenant fidelity number -- that is `main.py tally`, which this leaves
    untouched. Every user by default; --user narrows it. Always exits 0 once the pass
    ran: a non-zero exit reads as a crash to run_watch, and a user this could not tally
    is a finding (recorded as NOT_TALLIED/UNKNOWN on the page), not a crash."""
    import argparse

    from auth import AuthManager
    from config import Settings
    from db import MigrationDB
    from resilience import retry_on_google_error

    ap = argparse.ArgumentParser(description="Tally one or more users; writes nothing to either tenant.")
    ap.add_argument("--account-id", type=int)
    ap.add_argument("--user", action="append", help="limit to these source users")
    a = ap.parse_args(argv)
    settings = Settings(account_id=a.account_id)
    if why := user_signin.nobody(settings):
        print("NOT READY: " + why, flush=True)
        return 2
    db = MigrationDB(settings.db_path)
    auth = AuthManager(settings)
    pairs = [(r["source_email"], r["target_email"]) for r in db.all_identities()
            if r["entity_type"] == "user"]
    if a.user:
        want = {u.lower() for u in a.user}
        pairs = [p for p in pairs if p[0].lower() in want]
    retry = retry_on_google_error(max_retries=settings.max_retries)
    # Users side by side, as the migration runs them: a count is mostly waiting
    # on Google, each user's reads spend that user's own quota, and one user at
    # a time was ~6 minutes each -- 300 users, over a day, after every run.
    import os
    import threading
    from concurrent.futures import ThreadPoolExecutor

    workers = max(1, int(os.getenv("TALLY_WORKERS", "8") or 8))
    lock, done = threading.Lock(), [0]

    def one(pair) -> None:
        tally_user_and_save(auth, db, settings, pair[0], pair[1], retry)
        with lock:
            done[0] += 1
            print(f"tally: [{done[0]}/{len(pairs)}] {pair[0]}", flush=True)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(one, pairs))
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
