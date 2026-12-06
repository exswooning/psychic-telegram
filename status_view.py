"""status_view.py -- "where are we", in plain words, from the account's own ledger.

What an operator used to get from a string of SSH and ledger queries each time they asked for status, as one answer a
page can show. Plain on purpose: it says what has moved and what needs another pass, never how (no copy method, no limits,
no batches, no incident numbers). Those, for an operator only, are `internal`, added by the API for a superadmin.

Nothing here is invented: every number is a count of ledger rows, the chart's points are real timestamps, and there are no
dates for what has not happened yet.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

STATUS_LABEL = {"DONE": "Moved", "RUNNING": "In progress", "FAILED": "Second pass", "PENDING": "Waiting",
                "BLOCKED": "Needs you", "INTERRUPTED": "In progress", "AWAITING_DMS": "Moved, email pending"}
MAIL_OK = ("COUNTS_MATCH", "TARGET_HAS_EXTRAS_WELCOME", "SOURCE_DUPLICATES")
CLEAN_VERDICTS = ("IDENTICAL", "EMPTY")
RUN_LABEL = {"migrate": "Files and data transfer", "delta": "Catch-up transfer", "dms": "Email transfer",
             "verify": "Account checks", "user-tally": "Counting results", "repair": "Leftover fixes"}
MAX_POINTS = 240


def plain_note(note: str | None, status: str) -> str:
    """One calm sentence for why an account is not moved yet; the technical text stays in the ledger."""
    n = (note or "").lower()
    if status == "DONE":
        return ""
    if status in ("RUNNING", "INTERRUPTED"):
        return "Being moved now"
    if status == "PENDING":
        return "Waiting its turn"
    if status == "BLOCKED":
        return "Waiting on something outside the migration"
    if "no access" in n:
        return "The new account was not ready; it is retried in the final pass"
    if "no copy" in n or "not copied" in n:
        return "Some files still need copying"
    if "comment" in n:
        return "Some comments need a second read"
    return "A few items need a second try"


def _q(db, sql: str, args=()):
    try:
        return db.conn.execute(sql, args).fetchall()
    except sqlite3.Error:
        return []


def _stage(key: str, title: str, done: int, total: int, detail: str = "") -> dict:
    state = "done" if total and done >= total else "active" if done > 0 else "next"
    return {"key": key, "title": title, "done": done, "total": total, "state": state, "detail": detail}


def _progress(db, done_users: set[str]) -> list[dict]:
    """Accounts with every file moved, over time: each DONE user counted at the hour their last file or folder was recorded
    (a later pass that only touched contacts or tasks leaves that time alone)."""
    rows = _q(db, "SELECT source_user, MAX(created_at) FROM id_mapping WHERE type IN ('file','folder') GROUP BY source_user")
    stamps = sorted(r[1][:13] for r in rows if r[0] in done_users and r[1])
    if not stamps:
        return []
    points, n = [], 0
    for i, hour in enumerate(stamps, 1):
        n = i
        if i == len(stamps) or stamps[i][:13] != hour:
            points.append({"at": hour + ":00:00Z", "done": n})
    if len(points) > MAX_POINTS:
        step = -(-len(points) // MAX_POINTS)
        points = points[::step] + ([points[-1]] if points[-1] not in points[::step] else [])
    return points


def _activity(runs, limit: int = 10) -> list[dict]:
    out = []
    for r in runs:
        label = RUN_LABEL.get(r.get("jobName"))
        if not label:
            continue
        rc = r.get("rc")
        if r.get("running"):
            text, at = f"{label} is running", r.get("startedAt")
        elif rc == 0:
            text, at = f"{label} finished", r.get("finishedAt")
        elif rc is not None and rc < 0:
            text, at = f"{label} was paused", r.get("finishedAt")
        else:
            text, at = f"{label} stopped and will be retried", r.get("finishedAt")
        out.append({"at": at, "text": text})
        if len(out) >= limit:
            break
    return out


def build(db, *, runs=(), approved_at: str | None = None, domains: tuple[str, str] = ("", ""),
          now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    users = _q(db, "SELECT source_email, target_email, status, notes, services_done FROM identity_map "
                   "WHERE entity_type='user' ORDER BY source_email")
    total = len(users)
    by_status: dict[str, int] = {}
    svc = {"drive": 0, "contacts": 0, "tasks": 0, "calendar": 0}
    rows, attention = [], []
    for email, target, status, notes, sd in users:
        by_status[status] = by_status.get(status, 0) + 1
        have = {s for s in (sd or "").split(",") if s}
        for k in svc:
            svc[k] += k in have
        note = plain_note(notes, status)
        rows.append({"user": email.split("@")[0], "status": STATUS_LABEL.get(status, status.title()), "note": note})
        if status in ("FAILED", "BLOCKED"):
            attention.append({"user": email.split("@")[0], "note": note})
    done_users = {u[0] for u in users if u[2] == "DONE"}
    # Old ledgers kept no per-service note for some finished accounts (55 on a. -> b.): their records are the evidence, the same
    # rule the engine uses (main.SERVICE_EVIDENCE) -- never a reason to read an account as not moved.
    mapped = {r[0] for r in _q(db, "SELECT DISTINCT source_user FROM id_mapping WHERE type IN ('file','folder')")}
    svc["drive"] = sum(1 for e, _t, st, _n, sd in users if "drive" in (sd or "").split(",") or (st == "DONE" and e in mapped))
    items = {r[0]: r[1] for r in _q(db, "SELECT type, COUNT(*) FROM id_mapping WHERE type IN ('file','folder') GROUP BY type")}

    latest: dict[str, dict] = {}
    for (report,) in _q(db, "SELECT report FROM mail_count_checks ORDER BY checked_at DESC"):
        try:
            for u in json.loads(report).get("users") or []:
                latest.setdefault(u.get("source") or "", u)        # newest first: the first seen is the latest
        except (ValueError, TypeError, AttributeError):
            continue
    latest.pop("", None)
    mail_ok = sum(1 for u in latest.values() if u.get("verdict") in MAIL_OK)
    messages = sum(int(u.get("targetMessages") or 0) for u in latest.values() if u.get("verdict") in MAIL_OK)
    ver: dict[str, list[str]] = {}
    for u, v in _q(db, "SELECT source_user, verdict FROM user_verification"):
        ver.setdefault(u, []).append(v)
    clean = sum(1 for u, vs in ver.items() if all(v in CLEAN_VERDICTS for v in vs))

    extras_done = min(svc["contacts"], svc["tasks"], svc["calendar"])
    stages = [
        _stage("prepare", "Preparation", sum(1 for u in users if u[1]), total, "Accounts created and linked"),
        _stage("files", "Files and folders", svc["drive"], total),
        _stage("mail", "Email", mail_ok, total, "" if latest else "Not counted yet"),
        _stage("extras", "Calendar, contacts and tasks", extras_done, total,
               f"Contacts {svc['contacts']} of {total}, tasks {svc['tasks']} of {total}, calendar {svc['calendar']} of {total}"),
        _stage("checks", "Spot checks", clean, total, "Each account is checked as it finishes; the full comparison follows the final pass"),
        _stage("signoff", "Sign-off", 1 if approved_at else 0, 1, "You approve when you are happy"),
    ]
    failed = by_status.get("FAILED", 0) + by_status.get("BLOCKED", 0)
    if approved_at:
        headline = {"state": "approved", "text": "Approved: the migration is complete."}
    elif all(s["state"] == "done" for s in stages[:-2]):
        headline = {"state": "all_moved", "text": "Everything is moved. The full comparison and your sign-off come next."}
    elif failed and not by_status.get("RUNNING"):
        headline = {"state": "attention", "text": f"{failed} account{'s' if failed != 1 else ''} need a second pass."}
    else:
        headline = {"state": "on_track", "text": "The move is under way."}
    return {
        "generatedAt": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": domains[0], "target": domains[1], "headline": headline,
        "accounts": {"total": total, "moved": by_status.get("DONE", 0), "running": by_status.get("RUNNING", 0)
                     + by_status.get("INTERRUPTED", 0), "secondPass": failed, "waiting": by_status.get("PENDING", 0)},
        "counts": {"files": items.get("file", 0), "folders": items.get("folder", 0), "emails": messages},
        "stages": stages, "attention": attention, "activity": _activity(runs),
        "progress": _progress(db, done_users), "accountList": rows,
    }
