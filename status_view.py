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

STATUS_LABEL = {"DONE": "Migrated", "RUNNING": "In progress", "FAILED": "Second pass", "PENDING": "Waiting",
                "BLOCKED": "Needs you", "INTERRUPTED": "In progress", "AWAITING_DMS": "Migrated, email pending"}
from mail_completion import OK_VERDICTS as MAIL_OK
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
        return "Being migrated now"
    if status == "PENDING":
        return "Waiting its turn"
    if status == "BLOCKED":
        return "Waiting on something outside the migration"
    if "no access" in n:
        return "The new account was not ready; it is retried in the final pass"
    if "no copy" in n or "not copied" in n:
        return "Some files still need migrating"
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


def _kind_title(kind: str) -> str:
    """The plain title known_issues gives a kind of difference (the One-to-one page shows the same words)."""
    try:
        import known_issues
        for spec in list(known_issues.ISSUES) + list(known_issues.RUN_KINDS):
            if spec[0] == kind:
                return spec[3]
    except Exception:      # noqa: BLE001 - a title is a nicety; the kind's id still names it
        pass
    return "A difference not named yet" if kind == "unclassified" else kind


def _check(gate: dict | None) -> dict | None:
    """The newest parity gate, in plain words: how many accounts match exactly, what was accepted, and what is left,
    grouped by kind with the accounts it touches and whether Bitport repairs it or a person decides."""
    if not gate or not gate.get("users"):
        return None
    left: dict[str, dict] = {}
    for d in gate.get("differences") or []:
        k = left.setdefault(d.get("kind") or "unclassified", {"kind": d.get("kind") or "unclassified", "items": 0,
                                                               "accounts": set(), "who": d.get("how") or "person"})
        k["items"] += 1
        k["accounts"].add((d.get("user") or "").split("@")[0])
    unverified = {(u.get("user") or "").split("@")[0] for u in gate.get("unverified") or []}
    return {"verdict": gate.get("verdict"), "asOf": gate.get("asOf"), "users": gate.get("users"),
            "atParity": gate.get("usersAtParity"), "accepted": len(gate.get("accepted") or []),
            "notChecked": sorted(unverified),
            "left": [{"kind": k["kind"], "title": _kind_title(k["kind"]), "items": k["items"],
                      "accounts": sorted(k["accounts"]), "who": "Bitport repairs it" if k["who"] == "auto" else "Needs you"}
                     for k in sorted(left.values(), key=lambda k: -k["items"])]}


def build(db, *, runs=(), approved_at: str | None = None, domains: tuple[str, str] = ("", ""),
          now: datetime | None = None, gate: dict | None = None, active: bool = True) -> dict:
    now = now or datetime.now(timezone.utc)
    users = _q(db, "SELECT source_email, target_email, status, notes, services_done FROM identity_map "
                   "WHERE entity_type='user' ORDER BY source_email")
    if not active:          # a run that died leaves its people RUNNING: with no job, nobody is being migrated now
        users = [(e, t, "PENDING" if st in ("RUNNING", "INTERRUPTED") else st, nt, sd) for e, t, st, nt, sd in users]
    # A complete one-to-one check that found a service identical is stronger evidence than a count marker or a pass
    # note: a. -> b. read "Email 295 of 300" from 5 stale count verdicts while all 5 mailboxes were identical (13 Dec 2026).
    clean_svc = {(u, s) for u, s, v in _q(db, "SELECT source_user, service, verdict FROM user_verification")
                 if v in CLEAN_VERDICTS}
    total = len(users)
    by_status: dict[str, int] = {}
    svc = {"drive": 0, "contacts": 0, "tasks": 0, "calendar": 0}
    rows, attention = [], []
    for email, target, status, notes, sd in users:
        by_status[status] = by_status.get(status, 0) + 1
        have = {s for s in (sd or "").split(",") if s}
        for k in svc:
            svc[k] += k in have or (email, k) in clean_svc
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
    mail_ok = sum(1 for e, *_ in users if (latest.get(e) or {}).get("verdict") in MAIL_OK or (e, "gmail") in clean_svc)
    messages = sum(int(u.get("targetMessages") or 0) for u in latest.values() if u.get("verdict") in MAIL_OK)
    ver: dict[str, list[str]] = {}
    for u, v in _q(db, "SELECT source_user, verdict FROM user_verification"):
        ver.setdefault(u, []).append(v)
    clean = sum(1 for u, vs in ver.items() if all(v in CLEAN_VERDICTS for v in vs))

    extras_done = min(svc["contacts"], svc["tasks"], svc["calendar"])
    check = _check(gate)
    per_user = {e.split("@")[0]: v for e, v in ((gate or {}).get("perUser") or {}).items()}
    notes_of: dict[str, list[str]] = {}
    for k in (check or {}).get("left", []):
        for a in k["accounts"]:
            notes_of.setdefault(a, []).append(k["title"])
    for r in rows:
        v = per_user.get(r["user"])
        r["check"] = ("Matches" if v == "PARITY" else "Needs a look" if v == "NOT_PARITY"
                      else "Not checked yet" if per_user else "")
        r["checkNote"] = "; ".join(notes_of.get(r["user"], []))
    stages = [
        _stage("prepare", "Preparation", sum(1 for u in users if u[1]), total, "Accounts created and linked"),
        _stage("files", "Files and folders", svc["drive"], total),
        _stage("mail", "Email", mail_ok, total, "" if latest else "Not counted yet"),
        _stage("extras", "Calendar, contacts and tasks", extras_done, total,
               f"Contacts {svc['contacts']} of {total}, tasks {svc['tasks']} of {total}, calendar {svc['calendar']} of {total}"),
        (_stage("checks", "One-to-one check", check["atParity"], check["users"],
                f"Every item compared on both sides. {check['accepted']} difference(s) you accepted; "
                f"{sum(k['items'] for k in check['left'])} left") if check else
         _stage("checks", "Spot checks", clean, total, "Each account is checked as it finishes; the full comparison follows the final pass")),
        _stage("signoff", "Sign-off", 1 if approved_at else 0, 1, "You approve when you are happy"),
    ]
    failed = by_status.get("FAILED", 0) + by_status.get("BLOCKED", 0)
    if not total:
        headline = {"state": "empty", "text": "No accounts in this migration yet."}
    elif approved_at:
        headline = {"state": "approved", "text": "Approved: the migration is complete."}
    elif all(s["state"] == "done" for s in stages[:-2]) and check and check["verdict"] == "PARITY":
        headline = {"state": "all_moved", "text": "Everything is migrated and matches exactly. Your sign-off is next."}
    elif all(s["state"] == "done" for s in stages[:-2]) and check:
        n = check["users"] - check["atParity"]
        headline = {"state": "all_moved", "text": f"Everything is migrated. {check['atParity']} of {check['users']} accounts "
                                                  f"match exactly; {n} need{'s' if n == 1 else ''} a look below."}
    elif all(s["state"] == "done" for s in stages[:-2]):
        headline = {"state": "all_moved", "text": "Everything is migrated. The full comparison and your sign-off come next."}
    elif failed and not by_status.get("RUNNING"):
        headline = {"state": "attention", "text": f"{failed} account{'s' if failed != 1 else ''} need a second pass."}
    else:
        headline = {"state": "on_track", "text": "The migration is under way."}
    return {
        "generatedAt": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": domains[0], "target": domains[1], "headline": headline,
        "accounts": {"total": total, "moved": by_status.get("DONE", 0), "running": by_status.get("RUNNING", 0)
                     + by_status.get("INTERRUPTED", 0), "secondPass": failed, "waiting": by_status.get("PENDING", 0)},
        "counts": {"files": items.get("file", 0), "folders": items.get("folder", 0), "emails": messages},
        "stages": stages, "attention": attention, "activity": _activity(runs),
        "progress": _progress(db, done_users), "accountList": rows, "check": check,
    }
