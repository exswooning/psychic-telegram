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

STATUS_LABEL = {"DONE": "Migrated", "RUNNING": "In progress", "FAILED": "Not finished", "PENDING": "Waiting",
                "BLOCKED": "Needs you", "INTERRUPTED": "In progress", "AWAITING_DMS": "Migrated, email pending"}
from db import not_there
from mail_completion import OK_VERDICTS as MAIL_OK
from people_left import CALLED, listed
CLEAN_VERDICTS = ("IDENTICAL", "EMPTY")
# More in the new mailbox than the old one held: new mail and Google's welcome. The old mail is there all the same.
MAIL_THERE = (*MAIL_OK, "TARGET_HAS_EXTRAS")
MIGRATING = ("prepare", "files", "mail", "extras")      # the steps that are migrating; the rest is checking and deciding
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
    if status == "BLOCKED" and "no licence" in n:
        return "The new account has no licence yet. Add one in the new Workspace, and the next catch-up goes on by itself"
    if status == "BLOCKED":
        return ("Google does not let Bitport open this account. Check that it is switched on and has a licence, in the old "
                "and the new Workspace")
    if "no access" in n:
        return "The new account was not ready; the next run tries it again"
    if "no copy" in n or "not copied" in n:
        return "Some files still need migrating"
    if "comment" in n:
        return "Some comments still need checking"
    return "A few items need another try"


def _q(db, sql: str, args=()):
    """Rows, or none for a table this ledger does not have. `db` is a MigrationDB or a bare connection."""
    try:
        return getattr(db, "conn", db).execute(sql, args).fetchall()
    except sqlite3.Error:
        return []


def paused_until(db) -> str | None:
    """When a schedule asleep at Google's daily limit carries on by itself; None when there is none, or an operator paused it."""
    wake = next((r[0] for r in _q(db, "SELECT value FROM cap_state WHERE key='wake_at'")), None)
    return wake if wake and not _q(db, "SELECT 1 FROM cap_state WHERE key='paused' AND value='1'") else None


def _mail_checks(db) -> dict[str, dict]:
    """Each person's newest mailbox count (mail_completion), by their old address."""
    latest: dict[str, dict] = {}
    for (report,) in _q(db, "SELECT report FROM mail_count_checks ORDER BY checked_at DESC"):
        try:
            for u in json.loads(report).get("users") or []:
                latest.setdefault(u.get("source") or "", u)        # newest first: the first seen is the latest
        except (ValueError, TypeError, AttributeError):
            continue
    latest.pop("", None)
    return latest


def counts(db) -> dict:
    """What is in the new Workspace so far: files, folders, emails -- the one answer Home, the client's page and the final
    report give. They disagreed: infinex's report said 7 emails and 137 files beside 74 emails and 91 files (lesson 191).
    A person's emails are what the newest mailbox count found there, never more than the old mailbox holds (new mail is
    not migrated mail); before a first count, what the ledger records as delivered, by Bitport or by Google's import."""
    from config import DELIVERED_BY_DMS
    items = {r[0]: r[1] for r in _q(db, "SELECT type, COUNT(*) FROM id_mapping WHERE type IN ('file','folder') GROUP BY type")}
    latest, emails, uncounted = _mail_checks(db), 0, []
    for (user,) in _q(db, "SELECT source_email FROM identity_map WHERE entity_type IN ('user','left')"):
        u = latest.get(user) or {}
        if u.get("targetMessages") is None:
            uncounted.append(user)
        else:
            emails += min(int(u["targetMessages"]), int(u.get("sourceMessages") or u["targetMessages"]))
    if uncounted:
        sent = {r[0]: r[1] for r in _q(db, "SELECT source_user, COUNT(*) FROM audit_log WHERE item_type='message' AND "
                                           "status IN ('SUCCESS', ?) GROUP BY source_user", (DELIVERED_BY_DMS,))}
        emails += sum(sent.get(u, 0) for u in uncounted)
    return {"files": items.get("file", 0), "folders": items.get("folder", 0), "emails": emails}


def _people(n: int) -> str:
    return "1 person" if n == 1 else f"{n:,} people"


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
    """The plain title known_issues gives a kind of difference."""
    import known_issues
    return known_issues.for_a_person(kind)[0]


def _check(gate: dict | None) -> dict | None:
    """The newest parity gate, in plain words: how many accounts match exactly, what was accepted, and what is left,
    grouped by kind with the accounts it touches and whether Bitport repairs it or a person decides, and then what to do."""
    if not gate or not gate.get("users"):
        return None
    import known_issues
    left: dict[tuple, dict] = {}      # one kind can be Bitport's in one case and a person's in the next
    for d in gate.get("differences") or []:
        k = left.setdefault((d.get("kind") or "unclassified", d.get("how") or "person"), {
            "kind": d.get("kind") or "unclassified", "who": d.get("how") or "person", "items": 0, "accounts": set(), "what": [],
            "fine": True})
        k["items"] += 1
        k["accounts"].add(d.get("name") or (d.get("user") or "").split("@")[0])      # a shared drive is nobody's own
        k["what"] += [d["what"]] if d.get("what") and len(k["what"]) < 5 else []
        k["fine"] = k["fine"] and bool(d.get("fine"))
    unverified = {(u.get("user") or "").split("@")[0] for u in gate.get("unverified") or []}
    return {"verdict": gate.get("verdict"), "asOf": gate.get("asOf"), "users": gate.get("users"),
            "atParity": gate.get("usersAtParity"), "accepted": len(gate.get("accepted") or []), "theirs": gate.get("theirs") or 0,
            "notChecked": sorted(unverified),
            "left": [{"kind": k["kind"], "title": _kind_title(k["kind"]), "items": k["items"], "accounts": sorted(k["accounts"]),
                      **({"who": "Bitport repairs it"} if k["who"] == "auto" else
                         {"who": "Needs you", "what": k["what"], "fine": k["fine"],
                          "todo": known_issues.for_a_person(k["kind"], k["fine"])[1]})}
                     for k in sorted(left.values(), key=lambda k: -k["items"])]}


def build(db, *, runs=(), approved_at: str | None = None, domains: tuple[str, str] = ("", ""),
          now: datetime | None = None, gate: dict | None = None, active: bool = True, switch: str | None = None) -> dict:
    """`active`: a job of this migration runs (or is about to). `switch`: the domain switch is "due" or "done"; None when
    this migration has none (the new Workspace keeps its own domain)."""
    now = now or datetime.now(timezone.utc)
    people = "SELECT source_email, target_email, status, notes, services_done FROM identity_map WHERE {} ORDER BY source_email"
    # Left out of the runs until they have a licence (people_left), and still to be migrated: nothing here is finished without them.
    wait = "entity_type='left' AND notes LIKE '%has no licence yet'"
    users = _q(db, people.format(f"entity_type='user' OR {wait}"))
    nobody = [] if users else _q(db, people.format("entity_type='left'"))      # everybody is left out for now: what they have still counts
    users = users or nobody
    users = [(e, t, "BLOCKED" if (nt or "").endswith("has no licence yet") else st, nt, sd) for e, t, st, nt, sd in users]
    if not active:          # a run that died leaves its people RUNNING: with no job, nobody is being migrated now
        users = [(e, t, "PENDING" if st in ("RUNNING", "INTERRUPTED") else st, nt, sd) for e, t, st, nt, sd in users]
    # A complete one-to-one check that found a service identical is stronger evidence than a count marker or a pass
    # note: a. -> b. read "Email 295 of 300" from 5 stale count verdicts while all 5 mailboxes were identical (13 Dec 2026).
    clean_svc = {(u, s) for u, s, v in _q(db, "SELECT source_user, service, verdict FROM user_verification")
                 if v in CLEAN_VERDICTS}
    off = not_there(getattr(db, "conn", db))
    clean_svc |= {k for k, some in off.items() if not some}      # the old account never had it: nothing of it is missing (lesson 316)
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
        if status in ("DONE", "FAILED") and (lacks := [CALLED[s] for s in CALLED if (email, s) in off]):
            part = [CALLED[s] for s in CALLED if off.get((email, s)) and s not in have]
            note = (f"Their old account has no {listed(lacks)}" + (" any more" if any(off.get((email, s)) for s in CALLED) else "")
                    + (f", and not all of their {listed(part, 'and')} was migrated" if part else ""))
        rows.append({"user": email.split("@")[0], "status": STATUS_LABEL.get(status, status.title()), "note": note})
        # BLOCKED: nothing Bitport does again can open it, a person has to act. One notice names all without a licence.
        if status in ("FAILED", "BLOCKED") and "no licence" not in (notes or ""):
            attention.append({"user": email.split("@")[0], "note": note, "who": "Needs you" if status == "BLOCKED" else "Bitport"})
    done_users = {u[0] for u in users if u[2] == "DONE"}
    # Old ledgers kept no per-service note for some finished accounts (55 on a. -> b.): their records are the evidence, the same
    # rule the engine uses (main.SERVICE_EVIDENCE) -- never a reason to read an account as not moved.
    mapped = {r[0] for r in _q(db, "SELECT DISTINCT source_user FROM id_mapping WHERE type IN ('file','folder')")}
    svc["drive"] = sum(1 for e, _t, st, _n, sd in users if "drive" in (sd or "").split(",") or (st == "DONE" and e in mapped)
                       or off.get((e, "drive")) is False)
    latest = _mail_checks(db)
    mail_ok = sum(1 for e, *_ in users if (latest.get(e) or {}).get("verdict") in MAIL_THERE or (e, "gmail") in clean_svc)
    ver: dict[str, list[str]] = {}
    for u, v in _q(db, "SELECT source_user, verdict FROM user_verification WHERE source_user NOT IN "
                       "(SELECT source_email FROM identity_map WHERE entity_type='left')"):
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
    # Who left the company, or whose account or sign-in is gone for now, counts in nothing below; the runs go on without them.
    out = [(e, nt) for e, _t, _st, nt, _sd in _q(db, people.format(f"entity_type='left' AND NOT ({wait})"))]
    rows = ([] if nobody else rows) + [{"user": e.split("@")[0], "status": "Left out", "note": why or "", "check": "",
                                        "checkNote": ""} for e, why in out]
    stages = [
        _stage("prepare", "Preparation", sum(1 for u in users if u[1]), total, "Accounts created and linked"),
        _stage("files", "Files and folders", svc["drive"], total),
        _stage("mail", "Email", mail_ok, total, "" if latest else "Not counted yet"),
        _stage("extras", "Calendar, contacts and tasks", extras_done, total,
               f"Contacts {svc['contacts']} of {total}, tasks {svc['tasks']} of {total}, calendar {svc['calendar']} of {total}"),
        (_stage("checks", "Checking that both sides match", check["atParity"], check["users"],
                f"Every item is compared on both sides. {check['accepted']} difference(s) you accepted, "
                + (f"{check['theirs']} item(s) that people changed in their new accounts, " if check["theirs"] else "")
                + f"{sum(k['items'] for k in check['left'])} left") if check else
         _stage("checks", "Checking that both sides match", clean, total,
                "Each person is checked as they finish; the full comparison follows")),
        *([_stage("switch", "Domain switch", int(switch == "done"), 1, "The domain changes over to the new Workspace")]
          if switch == "done" or (switch and not approved_at) else []),
        _stage("signoff", "Approval", 1 if approved_at else 0, 1, "You approve when you are happy"),
    ]
    failed = by_status.get("FAILED", 0) + by_status.get("BLOCKED", 0)
    unfinished = [s for s in stages if s["key"] in MIGRATING and s["state"] != "done"]
    paused = None if active else paused_until(db)      # asleep, no job, and it carries on by itself: never "stopped"
    if not total:
        headline = {"state": "empty", "text": "No people in this migration yet."}
    elif approved_at:
        headline = {"state": "approved", "text": "Approved: the migration is complete."}
    elif nobody:
        headline = {"state": "on_track", "text": f"Nobody can be migrated right now: {_people(total)} "
                    f"{'is' if total == 1 else 'are'} left out. It goes on by itself once {'they are' if total == 1 else 'one of them is'} back."}
    elif not unfinished and check and check["verdict"] == "PARITY":
        headline = {"state": "all_moved", "text": "Everything is migrated and matches on both sides. Next: "
                    + ("the domain switch, then your approval." if switch == "due" else "your approval.")}
    elif not unfinished and check:
        n = check["users"] - check["atParity"]
        headline = {"state": "all_moved", "text": f"Everything is migrated. {check['atParity']} of {check['users']} people "
                                                  f"match on both sides; {n} still need{'s' if n == 1 else ''} a look." if n else
                    "Everybody matches on both sides. Still open: " + "; ".join(
                        f"{k['title'][0].lower()}{k['title'][1:]}" for k in check["left"]) + "."}
    elif not unfinished:
        headline = {"state": "all_moved", "text": "Everything is migrated. Next, every item is compared on both sides."}
    elif paused:
        headline = {"state": "on_track", "text": "The migration is taking a planned pause. It carries on by itself."}
    elif not active and by_status.get("DONE") == total:
        headline = {"state": "all_moved", "text": "Everyone is migrated. Not confirmed yet: " + ", ".join(
            f"{s['title'].lower()} for {_people(s['total'] - s['done'])}" for s in unfinished) + "."}
    elif not active:
        done = by_status.get("DONE", 0)
        headline = {"state": "attention", "text": f"Nothing is running now. {done:,} of {_people(total)} "
                    f"{'is' if total == 1 else 'are'} migrated" + (f"; {failed:,} could not be finished" if failed else "") + "."}
    else:
        headline = {"state": "on_track", "text": "The migration is under way."
                    + (f" {_people(failed)} will need another try." if failed else "")}
    if out and headline["state"] == "all_moved":      # no names here: the client's own page shows this line too
        headline["text"] += f" {_people(len(out))} {'is' if len(out) == 1 else 'are'} left out for now."
    # What nobody has there: switched off for everybody, or the old Workspace's subscription has ended (lesson 315).
    none = [s for s in CALLED if total and all((u[0], s) in off for u in users)]
    if none and headline["state"] == "all_moved":
        what = f"Nobody has their {listed([CALLED[s] for s in none], 'and')} in the old Workspace"
        headline["text"] = (f"{headline['text']} {what} any more: what is new there is no longer migrated."
                            if any(off[u[0], s] for u in users for s in none) else
                            f"{what}, so none of it was migrated. {headline['text'].replace('Everything is', 'Everything else is', 1)}")
    return {
        "generatedAt": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": domains[0], "target": domains[1], "headline": headline, "running": active, "wakeAt": paused,
        "accounts": {"total": total, "moved": by_status.get("DONE", 0), "running": by_status.get("RUNNING", 0)
                     + by_status.get("INTERRUPTED", 0), "secondPass": failed, "waiting": by_status.get("PENDING", 0)},
        "counts": counts(db),
        "stages": stages, "attention": attention, "activity": _activity(runs),
        "progress": _progress(db, done_users), "accountList": rows, "check": check,
    }
