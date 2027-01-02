#!/usr/bin/env python3
"""The parity gate: one command, one verdict for a migration (the 10/10 plan's acceptance test).

    python parity_gate.py --account-id 3 [--json]      (or --db path/to/migration.db)

PARITY       every user's every service was checked and is identical, or what differs is ACCEPTED
             (no API can carry it, somebody called it fine on the page, or the operator accepted it in known_differences.json);
NOT_PARITY   something differs that is not accepted -- each one named, with whether Bitport repairs it
             on its own (auto) or a person must act;
UNVERIFIED   a user/service was never checked, or its check could not finish. Never a pass.
Exit 0 / 1 / 2 in that order. Reads the ledger only; nothing is written anywhere.

What was not migrated on purpose is listed with its reason (the explained remainder) and does not
fail the gate: Google's own import refusals, files no API can copy, shares with nobody in the new Workspace.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from account_in_use import FINE, THEIRS
from config import NO_SERVICE
from db import not_there

HERE = Path(__file__).resolve().parent
SERVICES = ("drive", "gmail", "calendar", "contacts", "tasks", "directory")
BUCKETS = ("missing", "extras", "differences", "duplicates", "notCopied", "errors")      # of a saved check

# Which service an audit row's item type belongs to (account 3's ledger, 15 Nov 2026). Unknown types make
# every service of that user stale: a change nobody can place is a change to all of it.
SERVICE_OF = {**dict.fromkeys(("file", "file_edited_twice", "folder", "acl", "comment", "shortcut", "fallback", "transfer_route",
                               "link_rewrite", "shared_drive", "shared_drive_member", "form_link", "form_editor", "drive",
                               "acl_pass", "links_pass", "carried", "flagged_file", "source_change",
                               "source_link_reference", "staging_cleanup", "placement", "folder_shortcut", "incoming_share", "outsider_access", "outsider_copy"), "drive"),
              # A type missing here reads as a change to EVERY service: the DMS check's own duplicate trash made
              # five users' older directory checks STALE (a. -> b., 18 Nov 2026). tests/test_parity_gate.py
              # fails on a type the code writes that is in neither this map nor EVERY_SERVICE.
              **dict.fromkeys(("message", "message_link", "draft", "filter", "signature", "gmail", "label",
                               "dms_duplicate", "dms_draft_duplicate", "link_repair", "delegate", "forwarding", "message_labels", "reset_link_recovery",
                               "vault_message", "mail_duplicate", "link_pending"), "gmail"),
              **dict.fromkeys(("event", "calendar", "calendar_acl", "calendar_subscription", "resource",
                               "calendar_guest_readd", "event_link_repair"), "calendar"),
              **dict.fromkeys(("contact", "other_contact", "contact_group", "shared_contact"), "contacts"),
              # Keep is not one of SERVICES (no one-to-one check yet): a note touches no checked service.
              "keep_note": "keep",
              **dict.fromkeys(("task", "tasklist", "task_list"), "tasks"),
              **dict.fromkeys(("group", "group_member", "profile", "profile_photo", "sso_assignment", "sso_profile"),
                              "directory"),
              **dict.fromkeys(("chat_member", "chat_message", "chat_space"), "chat")}
# A whole-user failure (main.migrate_user): it does touch every service.
EVERY_SERVICE = {"user"}
# Kinds no API can carry, each named in the final report (known_issues says why for every one).
ACCEPTED_KINDS = {"chat.attributed", "chat.space_type", "chat.members", "chat.sender", "chat.not_migrated",
                  "drive.form_relinked", "drive.ab_test_residue", "gmail.link_scan_encrypted",
                  # operator, 24 Nov 2026: an outsider's file reaches the user as their own copy, the original stays
                  "drive.external_copy"}
# Differences the next catch-up resolves by itself: a file the client edited in the old Workspace after its copy. Not
# accepted (the copies differ until then), but while a catch-up schedule runs a gate finding only these opens no
# incident -- every edit of a client still at work there opened one (infinexcreation.com, 27 Dec 2026, lesson 144).
CATCH_UP_KINDS = {"drive.edited_on_source"}


def waiting_for_catch_up(result: dict, account_id) -> bool:
    """Every difference left is one the next scheduled catch-up copies (CATCH_UP_KINDS), and one is scheduled."""
    left = result.get("differences") or []
    if result.get("verdict") != "NOT_PARITY" or not left or any(d.get("kind") not in CATCH_UP_KINDS for d in left):
        return False
    try:
        import catch_up
        s = catch_up.state(account_id)
    except Exception:      # noqa: BLE001 - no schedule to read: nothing will copy them by itself
        return False
    return bool(s.get("everyHours")) and not s.get("stopped")


# Audit statuses that are a decision with a reason, not a failure.
REMAINDER = {
    "SKIPPED_UNEXPORTABLE": "Google gives it to nobody, its owner included (a Site, a Google Earth project ...); listed for a person",
    "SKIPPED_UNMAPPED_IDENTITY": "a share with a deleted account, or with somebody who has no account in the new Workspace",
    "SKIPPED_GRANTEE_NOT_ON_GOOGLE": "a share with someone who has no Google account",
    "SKIPPED_NOT_A_USER": "a group that is in a shared drive and has no group in the new Workspace",
    "SKIPPED_RESHARE_BY_OWNER": "an outsider's file: the user has a copy; only its owner can share the original again",
    "SKIPPED_NO_PERMISSION": "an outsider's file whose sharing this person may not read",
    "SKIPPED_OTHER_ORG_SHARED_DRIVE": "in another organisation's shared drive; stays there",
    "SKIPPED_NO_DOWNLOAD": "its owner or a rule of the old Workspace lets nobody download or copy it; listed for a person",
    "SKIPPED_LIMITED": "a folder only chosen people may open, and this person is not one of them",
    "SKIPPED_EXPORT_TOO_LARGE": "over Google's export limit and not copyable; download it by hand",
    "SKIPPED_UNRESOLVED_TARGET": "a shortcut to a file that has no copy",
    "SKIPPED_PARENT_NOT_MIGRATED": "copied, but its folder was not: it sits at the top of the Drive",
    "SKIPPED_PARENT_READ_ONLY": "copied to the top of its owner's Drive: they may no longer write in the folder it was in, "
                                "which has a shortcut to it",
    "SKIPPED_WITH_A_COLLEAGUE": "handed to this person in the old Workspace after it was migrated as a colleague's: that one copy "
                                "goes on, and this person may edit it",
    "SKIPPED_HANDED_OVER": "handed by this person to a colleague in the old Workspace after it was migrated: the colleague has the "
                           "current copy, and this person's stays as it was that day",
    "SKIPPED_ORPHAN_EXCEPTION": "a changed day of a repeating event whose series is not on the target",
    "SKIPPED_NO_ACCESS": "the person has no licence or mailbox for that service",
    NO_SERVICE: "the person's account in the old Workspace does not have that service (any more)",
    "SKIPPED_SERVICE_UNAVAILABLE": "the service is off for that person on the target",
    "OWED_STORAGE": "waits for storage on the target",
    "LINK_SCAN_ENCRYPTED": "an encrypted email: its links cannot be read, so it went through Google's import as it is",
}


def _rows(conn, sql, args=()):
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.Error:
        return None


def _accepted_by_operator(finding: dict, accepted: list[dict]) -> dict | None:
    for a in accepted:
        if a.get("sourceUser") not in (None, finding["user"]):
            continue
        if a.get("item") and a["item"] in finding["detail"]:
            return a
        # A whole kind, on one source domain only (operator, 13 Dec 2026: a. -> b.'s events cancelled on the source).
        if not a.get("item") and a.get("kind") == finding["kind"] and a.get("sourceDomain") \
                and finding["user"].rsplit("@", 1)[-1].lower() == a["sourceDomain"].lower():
            return a
    return None


def judged(account_id) -> tuple:
    """Every service, without the directory where the old Workspace has no administrator: nobody can read a profile
    there, so none is migrated or checked (verify_sample.run), and the verdict never left UNVERIFIED (lesson 273)."""
    try:
        from config import Settings
        alone = account_id is not None and Settings(account_id=account_id).source_auth == "user"
    except Exception:      # noqa: BLE001 - cannot tell: everything has to be checked
        alone = False
    return tuple(s for s in SERVICES if not (alone and s == "directory"))


def _to_decide(finding: dict, detail: str) -> dict:
    """What a person has to look at, with its name. `fine`: they can say that it is fine as it is, and the next check keeps to
    that (account_in_use.set_apart)."""
    try:
        item = json.loads(detail)
    except ValueError:
        item = None
    item = item if isinstance(item, dict) else {}
    return {"what": str(item.get("item") or item.get("name") or "")[:120],
            "fine": finding["category"] in ("differences", "missing") and finding["service"] not in ("directory", "chat")
            and bool(item.get("source"))}


def assess(conn, accepted: list[dict] | None = None, dms_failed: int | None = None,
           services: tuple | None = None) -> dict:
    """`services`: only these (a Drive-only migration is judged on Drive -- dharan.gov.np, 24 Nov 2026)."""
    import known_issues
    conn.row_factory = sqlite3.Row
    accepted = accepted or []
    auto = {i[0] for i in known_issues.ISSUES if i[6]}
    import domain_guard
    users = [r[0] for r in (_rows(conn, "SELECT source_email FROM identity_map WHERE entity_type='user'") or [])]
    aid = domain_guard.ledger_account((_rows(conn, "PRAGMA database_list") or [(0, "", "")])[0][2])
    users = [u for u in users if not domain_guard.hidden(u, aid)]      # another account's protected users
    services = services or judged(aid)
    checks = {(r["source_user"], r["service"]): r for r in
              (_rows(conn, "SELECT source_user, service, verdict, verified_at, payload FROM user_verification") or [])}
    # As of: a check older than the user's last write by the run or the DMS reconciliation describes a state
    # that no longer exists, so it cannot pass (the source is live; a verdict needs its moment).
    last_write = {}       # (user, service) -> last change; service None = an item type that names no service

    def note(user, service, t):
        if t and t > last_write.get((user, service), ""):
            last_write[(user, service)] = t
    off = not_there(conn)
    for u, kind, t in _rows(conn, "SELECT source_user, item_type, MAX(timestamp) FROM audit_log WHERE status<>? "
                                  "GROUP BY source_user, item_type", (NO_SERVICE,)) or []:
        note(u, SERVICE_OF.get(kind), t)
    for u, t in _rows(conn, "SELECT source_user, MAX(checked_at) FROM mail_reconciliation_items GROUP BY source_user") or []:
        note(u, "gmail", t)
    unverified, differs, accepted_out, per_user = [], [], [], {}
    opened, apart = {}, set()
    why = "resolution_reason" if any(c[1] == "resolution_reason" for c in _rows(
        conn, "PRAGMA table_info(verification_repair_queue)") or []) else "NULL"      # a ledger no check has opened since lesson 326
    for r in _rows(conn, f"SELECT source_user, service, finding_key, category, item_id, detail, issue, state, {why} AS why "
                         f"FROM verification_repair_queue WHERE state NOT IN ('RESOLVED','OUT_OF_SCOPE') OR {why} IN (?,?)",
                   (THEIRS, FINE)) or []:
        if r["why"] == THEIRS:
            apart.add((r["source_user"], r["service"], r["item_id"]))
            continue
        kind = r["issue"] if r["issue"] and r["issue"] != "unclassified" else known_issues.classify(r["service"], r["detail"])
        finding = {"user": r["source_user"], "service": r["service"], "category": r["category"], "item": r["item_id"],
                   "key": r["finding_key"], "kind": kind, "detail": str(r["detail"])[:400], "state": r["state"]}
        if r["why"] != FINE:
            opened.setdefault((r["source_user"], r["service"]), []).append((finding, r["detail"]))
        elif r["source_user"] in users:
            accepted_out.append({**finding, "why": "somebody looked at it and said it is fine as it is"})
    # Of these, what the last check named and is not open any more was called fine since.
    settled = {(u, s) for u, s, _ in apart} | {(a["user"], a["service"]) for a in accepted_out}
    for user in sorted(users):
        state = "PARITY"
        for svc in services:
            if off.get((user, svc)) is False:      # the old account never had it: nothing to migrate, nothing to compare
                continue
            row = checks.get((user, svc))
            verdict = row["verdict"] if row else "NOT_VERIFIED"
            changed = max(last_write.get((user, svc), ""), last_write.get((user, None), ""))
            if row and (row["verified_at"] or "") < changed and (user, svc) not in off:      # gone: it was compared for the last time
                verdict = f"STALE (checked {row['verified_at']}, changed {changed})"
            if verdict == "IDENTICAL":
                continue
            if verdict != "DIFFERENCES":
                unverified.append({"user": user, "service": svc, "verdict": verdict})
                state = "UNVERIFIED" if state == "PARITY" else state
                continue
            found = opened.get((user, svc), [])
            if not found:       # no queued finding: name it from the check's own result, or call it unexplained
                try:
                    saved = json.loads(row["payload"] or "{}")
                except (TypeError, ValueError):
                    saved = {}
                named = [k for k in BUCKETS if saved.get(k)]
                if (user, svc) in settled:
                    named = [k for k in named if k not in ("differences", "missing")]
                    if not named:
                        continue
                for k in named or ["unnamed"]:
                    n = len(saved[k]) if k in saved and isinstance(saved[k], list) else saved.get(k)
                    differs.append({"user": user, "service": svc, "kind": f"{svc}.{k}" if named else "unnamed",
                                    "how": "person", "detail": f"{n} in the saved check" if named else
                                    "the check found differences but recorded no finding"})
                state = "NOT_PARITY"
            for f, detail in found:
                op = _accepted_by_operator(f, accepted)
                if f["kind"] in ACCEPTED_KINDS or op:
                    accepted_out.append({**f, "why": (op or {}).get("why") or "no API can carry it (known_issues)"})
                    continue
                # The repair's own word wins: a finding it handed to a person (NEEDS_ATTENTION) is a person's, even
                # of a kind automatic in other cases -- read as "auto", it told the operator Bitport would fix a Doc
                # no repair can rebuild (drive.native_structure, t02, VM, 29 Nov 2026).
                how = "person" if f.get("state") == "NEEDS_ATTENTION" else "auto" if f["kind"] in auto else "person"
                differs.append({**f, "how": how, **(_to_decide(f, detail) if how == "person" else {})})
                state = "NOT_PARITY"
        per_user[user] = state

    remainder = [{"status": r[0], "count": r[1], "why": REMAINDER[r[0]]} for r in
                 _rows(conn, "SELECT status, COUNT(*) FROM audit_log WHERE status IN (%s) GROUP BY status"
                       % ",".join("?" * len(REMAINDER)), tuple(REMAINDER)) or []]
    if dms_failed:
        remainder.append({"status": "DMS_FAILED", "count": dms_failed,
                          "why": "Google's Data Migration Service refused these emails; the console names no ids"})
    failed = [dict(r) for r in _rows(conn, "SELECT source_user, item_type, status, substr(error_message,1,160) AS error "
                                           "FROM audit_log WHERE status LIKE 'FAIL%' AND source_user NOT IN (SELECT "
                                           "source_email FROM identity_map WHERE entity_type='left') LIMIT 200") or []]
    for f in failed:
        differs.append({"user": f["source_user"], "service": f["item_type"], "kind": "run.failed", "how": "auto",
                        "detail": f["error"] or f["status"]})

    # No person's own check covers a shared drive nobody could read, or a folder in one: it was in no verdict at all
    # (lessons 167, 256).
    for r in _rows(conn, "SELECT source_user, item_id, status, error_message FROM audit_log "
                         "WHERE item_type='shared_drive' AND status LIKE 'SKIPPED%' "
                         "OR status='SKIPPED_LIMITED' AND error_message LIKE '%in a shared drive:%'") or []:
        differs.append({"user": r["source_user"], "service": "drive", "kind": "shared_drive.not_copied", "how": "person",
                        "item": r["item_id"], "detail": f"{r['status']}: {r['error_message'] or ''}"[:300],
                        "name": (r["error_message"] or r["item_id"]).split(":")[0][:120]})
    verdict = ("UNVERIFIED" if unverified or not users else "NOT_PARITY" if differs else "PARITY")
    return {"verdict": verdict, "users": len(users),
            "usersAtParity": sum(1 for s in per_user.values() if s == "PARITY"),
            "perUser": per_user, "unverified": unverified, "differences": differs,
            "accepted": accepted_out, "theirs": len(apart), "remainder": remainder}


def _dms_failed(account_id) -> int | None:
    try:
        with open(HERE / "logs" / "dms" / str(account_id) / "metrics.json") as f:
            return int((json.load(f).get("metrics") or {}).get("Emails failed") or 0)
    except (OSError, ValueError, TypeError):
        return None


def report(result: dict) -> str:
    out = [f"PARITY GATE: {result['verdict']}  ({result['usersAtParity']}/{result['users']} users at parity)"]
    if result["unverified"]:
        out.append(f"\nNot verified ({len(result['unverified'])}):")
        out += [f"  {u['user']} {u['service']}: {u['verdict']}" for u in result["unverified"][:60]]
    if result["differences"]:
        by = {}
        for d in result["differences"]:
            by.setdefault((d["kind"], d["how"]), []).append(d)
        out.append(f"\nDifferences that fail the gate ({len(result['differences'])}), by kind:")
        for (kind, how), ds in sorted(by.items(), key=lambda x: -len(x[1])):
            users = sorted({d.get("name") or d["user"].split("@")[0] for d in ds})
            out.append(f"  {len(ds):>6}  {kind}  [{'Bitport repairs it' if how == 'auto' else 'a person must act'}]  "
                       f"users: {', '.join(users[:8])}{' ...' if len(users) > 8 else ''}")
    if result["accepted"]:
        out.append(f"\nAccepted differences ({len(result['accepted'])}):")
        out += [f"  {a['user'].split('@')[0]} {a['service']} {a['kind']}: {a['why'][:120]}" for a in result["accepted"][:30]]
    if result.get("theirs"):
        out.append(f"\nChanged by people in their new accounts since, and left as it is: {result['theirs']} item(s)")
    if result["remainder"]:
        out.append("\nNot migrated, with the reason:")
        out += [f"  {r['count']:>6}  {r['status']}: {r['why']}" for r in result["remainder"]]
    return "\n".join(out)


def accepted_kinds(source_domain: str) -> dict[str, str]:
    """Whole kinds the operator accepted for this source domain -> why (the One-to-one page shows them as accepted)."""
    d = (source_domain or "").lower()
    return {a["kind"]: a.get("why") or "accepted by the operator" for a in _accepted_list()
            if a.get("kind") and not a.get("item") and (a.get("sourceDomain") or "").lower() == d and d}


def _accepted_list() -> list[dict]:
    try:
        return json.loads((HERE / "known_differences.json").read_text()).get("accepted", [])
    except (OSError, ValueError):
        return []


def record(account_id: int, db_path: str) -> dict:
    """Run the gate for an account and put the verdict where an operator looks: the report folder
    (parity-gate-<time>.json and parity-gate-latest.json) and an incident while it is not PARITY, closed by
    the first PARITY verdict. Called by api_server once the verify after the DMS exits cleanly."""
    import datetime
    import run_watch
    conn = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    try:
        result = assess(conn, _accepted_list(), _dms_failed(account_id))
    finally:
        conn.close()
    result["asOf"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = HERE / "logs" / "reports" / str(account_id)
    out.mkdir(parents=True, exist_ok=True)
    text = json.dumps(result, indent=1, ensure_ascii=False)
    (out / f"parity-gate-{result['asOf'].replace(':', '')}.json").write_text(text)
    (out / "parity-gate-latest.json").write_text(text)
    fingerprint = f"parity_gate:{account_id}"
    waiting = waiting_for_catch_up(result, account_id)
    if result["verdict"] == "PARITY" or waiting:
        why = (f"the parity gate read PARITY at {result['asOf']}" if not waiting else
               f"at {result['asOf']} only {len(result['differences'])} file(s) edited in the old Workspace since the "
               "last copy differ; the next scheduled catch-up copies them")
        # Every open or acknowledged one: the newest 100 open missed an older or acknowledged gate incident,
        # which then never closed (lesson 118).
        for inc in (run_watch.list_incidents("open", account_id=account_id, limit=None)
                    + run_watch.list_incidents("acknowledged", account_id=account_id, limit=None)):
            if inc.get("fingerprint") == fingerprint:
                run_watch.resolve(inc["id"], why)
    else:
        run_watch.open_incident(
            kind="parity_gate", title=f"Not at parity: {result['verdict']}",
            summary=report(result)[:1500], account_id=account_id, job_name="verify",
            fingerprint=fingerprint, severity="warn", brief_text=report(result))
    return result


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account-id", type=int)
    ap.add_argument("--db")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--services", help="comma-separated: judge only these services (a Drive-only migration: drive)")
    args = ap.parse_args(argv)
    db = args.db or (HERE / "data" / "accounts" / str(args.account_id) / "migration.db" if args.account_id
                     else os.getenv("MIGRATION_DB", "migration.db"))
    accepted = _accepted_list()
    conn = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    try:
        result = assess(conn, accepted, _dms_failed(args.account_id) if args.account_id else None,
                        tuple(x.strip() for x in args.services.split(",")) if args.services else None)
    finally:
        conn.close()
    print(json.dumps(result, indent=1, ensure_ascii=False) if args.json else report(result))
    return {"PARITY": 0, "NOT_PARITY": 1}.get(result["verdict"], 2)


if __name__ == "__main__":
    sys.exit(main())
