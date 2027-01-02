"""
client_report.py -- the migration report a CLIENT reads and acts on, from the account's ledger.

Bitport's run reports (run_report.py) are for the operator: benchmarks, failure families,
incidents. A similar tool's client (yipl.com.np, Dec 2026) was handed a workbook instead: scope
before and after per user, every open item with its link and what to do, and the administrator's
to-do list. This is that, from what the ledger already records. Read-only; it never mails anyone
(the ready-to-send messages are for the client to send).

  python client_report.py --account-id 5 [--out DIR] [--no-dns]

Writes DIR/index.html (prints to PDF) and one CSV per open list (opens in Excel or Sheets).
"""
from __future__ import annotations

import argparse
import collections
import csv
import html
import json
import os
import sys
from datetime import datetime, timezone

from config import HANDED_OVER, NO_SERVICE, OVER_DAILY_CAP, OWED_GRANT, WITH_A_COLLEAGUE, no_copy

OPEN_URL = "https://drive.google.com/open?id="

# What no tool moves -- said once, so nobody expects it.
NOT_BY_ANY_TOOL = [
    ("Google Photos", "Not migrated by any Google API: Google Takeout per user, if needed."),
    ("Gemini history", "Stays with the old account."),
    ("Analytics, Search Console, Tag Manager, Looker Studio, Ads, YouTube",
     "Access belongs to the old Google account. Before it is suspended, each old admin of those properties "
     "adds the new address (Analytics: Admin -> Account access management -> + -> Administrator)."),
]
# Migrated only when asked for (config.chat_by_default), so a migration without it says so while there is still time.
CHAT_LEFT = ("Google Chat", "Not migrated, because it was not asked for. Ask for it before the old Workspace is closed: "
             "the conversations are lost with it.")
# The Admin console settings Google exposes to no API: compared in both consoles by a person.
CHECK_BY_HAND = [
    ("Gmail", "Routing: routing rules, default routing, catch-all, split delivery"),
    ("Gmail", "Compliance: content, objectionable content, attachment compliance, footer"),
    ("Gmail", "Spam, phishing and malware: inbound gateway, allowlists, blocked and approved senders"),
    ("Gmail", "Hosts, outbound gateway, SMTP relay"),
    ("Gmail", "Authenticate email: DKIM key generated AND started for the final domain"),
    ("Gmail", "End-user access: automatic forwarding, POP/IMAP, per-user outbound gateways"),
    ("Domain / DNS", "MX, SPF, DKIM, DMARC for the domain once it moves (checked below where possible)"),
    ("Directory", "Custom attributes, directory visibility, contact sharing, external directory"),
    ("Security", "API controls: trusted/blocked apps, domain-wide delegation entries"),
    ("Security", "SSO with a third-party IdP, password policy, login challenges, alert rules"),
    ("Devices", "Mobile device management, endpoint verification, context-aware access"),
    ("Buildings and resources", "Meeting rooms and equipment for Calendar"),
    ("Admin roles", "Custom admin roles and who holds them"),
    ("Billing", "Licences and storage: enough for every user and the copied files"),
]


def _rows(conn, sql, args=()):
    try:
        return conn.execute(sql, args).fetchall()
    except Exception:      # noqa: BLE001 - a table an older ledger lacks is an empty list, not a crash
        return []


def _first_line(text: str | None) -> str:
    return (text or "").split("\n", 1)[0][:200]


def name_and_reason(conn, sid: str, err: str | None) -> tuple[str, str]:
    """A file that stayed behind: its name and why (drive_engine._named). Records from before lesson 270 have no name; the
    list of the old Drive that a run keeps has it."""
    err = err or ""
    if err.startswith("file: "):
        name, _, reason = err[len("file: "):].partition("\n")
        return name, reason
    kept = _rows(conn, "SELECT source_snapshot FROM migration_source_manifest WHERE source_id=? LIMIT 1", (sid,))
    try:
        item = json.loads(kept[0][0] or "{}") if kept else {}
    except ValueError:
        item = {}
    return item.get("name") or "", no_copy(item.get("mimeType") or "")[1] if err == "capabilities.canDownload=false" else err


def collect(conn, target_domain: str = "") -> dict:
    """Every section as plain rows: (title, explanation, header, rows)."""
    import known_issues
    tgt = {r[0]: r[1] for r in _rows(conn, "SELECT source_email, target_email FROM identity_map WHERE entity_type IN ('user','left')")}
    name_of = {r[0]: r[1] for r in _rows(conn, "SELECT source_id, source_name FROM id_mapping WHERE source_name IS NOT NULL")}
    copy_of = {r[0]: r[1] for r in _rows(conn, "SELECT source_id, target_id FROM id_mapping WHERE type IN ('file','folder')")}
    T = lambda u: tgt.get(u, u)      # noqa: E731
    link = lambda sid: OPEN_URL + (copy_of.get(sid) or sid)      # noqa: E731

    per_user = []
    counts = collections.defaultdict(collections.Counter)
    for u, typ, n in _rows(conn, "SELECT source_user, type, COUNT(*) FROM id_mapping GROUP BY 1,2"):
        counts[u][typ] = n
    fails = collections.defaultdict(collections.Counter)
    for u, typ, n in _rows(conn, "SELECT source_user, item_type, COUNT(*) FROM audit_log WHERE status LIKE 'FAILED%' GROUP BY 1,2"):
        fails[u][typ] = n
    status = {u: f"Left out: {why}" if kind == "left" else st for u, st, kind, why in _rows(
        conn, "SELECT source_email, status, entity_type, notes FROM identity_map WHERE entity_type IN ('user','left')")}
    for u in sorted(status):
        c, f = counts[u], fails[u]
        per_user.append([u, T(u), status[u], c["file"], c["folder"], c["message"], c["event"], c["contact"],
                         sum(f.values()), ", ".join(f"{n} {t}" for t, n in f.most_common(3))])

    def audit(where, args=()):
        return _rows(conn, f"SELECT source_user, item_id, item_type, status, error_message FROM audit_log WHERE {where} "
                           "ORDER BY source_user", args)

    not_copied = []
    for u, sid, typ, st, err in audit("item_type IN ('file','folder') AND (status LIKE 'FAILED%' OR status IN (?, "
                                      "'SKIPPED_UNEXPORTABLE', 'SKIPPED_NO_DOWNLOAD'))", (OVER_DAILY_CAP,)):
        kind = known_issues.classify_failure(typ, err or "") if st.startswith("FAILED") else st
        k = next((r for r in known_issues.RUN_KINDS if r[0] == kind), None)
        name, why = name_and_reason(conn, sid, err)
        why, _, how = why.partition(": ") if st.startswith("SKIPPED") else (why, "", "")
        todo = k[5] if k else how[:1].upper() + how[1:] or {
            "SKIPPED_UNEXPORTABLE": "No API copies it: rebuild it, or export it by hand from the old account.",
            OVER_DAILY_CAP: "Over Google's daily allowance: the next run migrates it."}.get(
            st, "The next run retries it; if it stays, open it from the old account.")
        if st == "SKIPPED_NO_DOWNLOAD":
            todo += ". Somebody else's file: its owner allows it, or shares it with the new address"
        not_copied.append([T(u), name_of.get(sid) or name or _first_line(err), st, _first_line(why), todo, link(sid)])

    incoming, by_owner = [], collections.defaultdict(lambda: [0, set()])
    nobodys = "(an outside organisation's shared drive: ask whoever shared it)"      # Google names no owner for what lies in one
    for u, sid, typ, st, err in audit("item_type='incoming_share' AND status='SKIPPED_RESHARE_BY_OWNER'"):
        try:
            d = json.loads(err or "{}")
        except ValueError:
            d = {}
        owner = d.get("owner") or nobodys
        incoming.append([owner, d.get("name") or name_of.get(sid, sid), "folder" if d.get("folder") else "file",
                         T(u), d.get("role") or "reader", d.get("link") or OPEN_URL + sid])
        by_owner[owner][0] += 1
        by_owner[owner][1].add(T(u))
    for u, sid, typ, st, err in audit("status='SKIPPED_OTHER_ORG_SHARED_DRIVE'"):
        incoming.append([nobodys, _first_line(err), "file", T(u), "", OPEN_URL + sid])
        by_owner[nobodys][0] += 1
        by_owner[nobodys][1].add(T(u))
    messages = [[o, n, ", ".join(sorted(us)),
                 f"Hello, we have moved to a new Google Workspace. Files you shared with our team were shared with our "
                 f"old accounts. Could you please share the {n} item(s) listed again with: {', '.join(sorted(us))} "
                 f"(same access as before)? Thank you."]
                for o, (n, us) in sorted(by_owner.items(), key=lambda kv: -kv[1][0])]

    outsiders = []
    for u, key, typ, st, err in audit("item_type='acl' AND status IN ('SKIPPED_GRANTEE_NOT_ON_GOOGLE', ?)", (OWED_GRANT,)):
        sid, _, who = (key or "").partition(":")
        todo = ("Has no Google account: the owner shares it again (Google then emails an invitation)."
                if st == "SKIPPED_GRANTEE_NOT_ON_GOOGLE" else
                "Their new account does not exist yet: shared automatically once it does.")
        outsiders.append([T(u), name_of.get(sid, sid), who, todo, link(sid)])

    forms = [[T(u), name_of.get(sid, sid), err.split("to add by hand:", 1)[-1].strip()[:300], link(sid)]
             for u, sid, typ, st, err in audit("error_message LIKE '%to add by hand%'")]

    gmail_by_hand = {
        "SKIPPED_SIGNATURE_IMAGE_TOO_LARGE": "The signature's text is there; re-add its logo as a linked image "
                                             "(Gmail -> Settings -> Signature -> Insert image -> web address).",
        "SKIPPED_FILTER_FORWARD_UNVERIFIED": "A filter forwarding to an outside address: re-create it in Gmail -> "
                                             "Settings -> Filters (Google emails the address to confirm).",
        "SKIPPED_ALIAS_NOT_ON_TARGET": "A send-as alias: add it in Gmail -> Settings -> Accounts (Google confirms "
                                       "by email), then its signature.",
        "SKIPPED_WOULD_EMAIL_OUTSIDER": "Forwarding to an outside address: add it in Gmail -> Settings -> Forwarding.",
    }
    gmail = [[T(u), typ, _first_line(err), gmail_by_hand.get(st, "Set it again in Gmail settings.")]
             for u, sid, typ, st, err in audit("item_type IN ('signature','filter','forwarding') AND (status LIKE 'FAILED%' "
                                               "OR status IN (" + ",".join("?" * len(gmail_by_hand)) + "))",
                                               tuple(gmail_by_hand))]

    no_service = [[T(u), typ, _first_line(err)] for u, sid, typ, st, err in audit("status IN ('SKIPPED_NO_ACCESS', ?)", (NO_SERVICE,))]
    why_there = {"SKIPPED_PARENT_NOT_MIGRATED": "Its folder belonged to someone outside the migration; it is in the owner's My Drive.",
                 "SKIPPED_PARENT_READ_ONLY": "Its owner may no longer edit the colleague's folder it was in; it is in the owner's "
                                             "My Drive, and that folder has a shortcut to it."}
    at_root = [[T(u), name_of.get(sid, sid), why_there[st], link(sid)] for u, sid, typ, st, err in audit(
        "status IN (" + ",".join("?" * len(why_there)) + ")", tuple(why_there))]

    after = {WITH_A_COLLEAGUE: "To make them its owner there too, its owner opens it: Share, Transfer ownership (Google may write to them).",
             HANDED_OVER: "Delete this older copy once nobody needs it."}
    handed = [[T(u), *map(_first_line, name_and_reason(conn, sid, err)), after[st], OPEN_URL + next(
        (r[0] for r in _rows(conn, "SELECT target_id FROM id_mapping WHERE source_id=? AND type=? ORDER BY source_user<>?", (sid, typ, u))), sid)]
        for u, sid, typ, st, err in audit("status IN (?, ?)", tuple(after))]

    dups = [[name_of.get(sid) or sid, n, users] for sid, n, users in _rows(
        conn, "SELECT source_id, COUNT(*), GROUP_CONCAT(source_user, ', ') FROM id_mapping WHERE type='file' "
              "AND source_id NOT IN (SELECT item_id FROM audit_log WHERE status=?) "
              "GROUP BY source_id HAVING COUNT(*) > 1 ORDER BY 2 DESC", (HANDED_OVER,))]

    checks = collections.Counter(r[0] for r in _rows(conn, "SELECT kind FROM fidelity_audit"))
    chat = _rows(conn, "SELECT 1 FROM id_mapping WHERE type='chat_space' LIMIT 1")
    return {"left_behind": ([] if chat else [CHAT_LEFT]) + NOT_BY_ANY_TOOL, "per_user": per_user, "not_copied": not_copied, "incoming": incoming, "messages": messages,
            "outsiders": outsiders, "forms": forms, "gmail": gmail, "no_service": no_service,
            "at_root": at_root, "handed_over": handed, "dups": dups, "checks": dict(checks)}


SECTIONS = [  # key, title, what it is, header
    ("not_copied", "Files not copied", "Each with why and what to do.",
     ["User", "Item", "Status", "Reason", "What to do", "Link"]),
    ("incoming", "Shares only their outside owner can give again",
     "The user keeps a copy, but Google does not move a share to a new account and a migration may not re-share "
     "someone else's file. Send each owner the message in the next list.",
     ["Outside owner", "Item", "Kind", "Share with", "Role", "Link"]),
    ("messages", "Message per outside owner", "Ready to send, by the client. Bitport never mails anyone.",
     ["Outside owner", "Items", "Users", "Message"]),
    ("outsiders", "Our files outside people can no longer open", "Shares Bitport could not make for them.",
     ["Owner", "Item", "Person", "What to do", "Link"]),
    ("forms", "Forms to finish by hand", "What the Forms API cannot create (file-upload questions and the like).",
     ["Owner", "Form", "To add", "Link"]),
    ("gmail", "Gmail settings to finish by hand", "", ["User", "Setting", "Detail", "What to do"]),
    ("no_service", "Services an account does not have", "No licence, or the service is switched off for it. Once the account "
     "has it, the next catch-up migrates it.", ["User", "Service", "Detail"]),
    ("at_root", "Items left in their owner's My Drive", "", ["Owner", "Item", "Why", "Link"]),
    ("handed_over", "Handed to a colleague after it was migrated", "In the old Workspace each belongs to somebody else by now. "
     "Nothing is missing.", ["User", "Item", "What happened", "What to do", "Link"]),
    ("dups", "Copies of one outside file", "An outsider's file shared with several users is copied once per user "
     "(each keeps their own). Delete the extra copies once users confirm.", ["Item", "Copies", "Users"]),
]


def write(data: dict, out: str, title: str, todo: list[tuple[str, str, str]]) -> str:
    os.makedirs(out, exist_ok=True)
    e = html.escape
    parts = [f"<!DOCTYPE html><meta charset=utf-8><title>{e(title)}</title><style>body{{font:13px sans-serif;"
             "margin:2em}}table{{border-collapse:collapse;margin:.5em 0 2em}}td,th{{border:1px solid #ccc;padding:3px 6px;"
             "vertical-align:top}}th{{background:#1f3a60;color:#fff}}</style>",
             f"<h1>{e(title)}</h1><p>From the migration ledger, {datetime.now(timezone.utc):%d %b %Y %H:%M} UTC.</p>"]

    def table(header, rows):
        cell = lambda v: (f'<a href="{e(str(v))}">Open</a>' if str(v).startswith("https://") else e(str(v)))  # noqa: E731
        return ("<table><tr>" + "".join(f"<th>{e(h)}</th>" for h in header) + "</tr>"
                + "".join("<tr>" + "".join(f"<td>{cell(v)}</td>" for v in r) + "</tr>" for r in rows) + "</table>")

    parts.append("<h2>Still to do by the administrator</h2>" + table(["", "What", "How"], todo))
    parts.append("<h2>Per user</h2>" + table(["Source", "Target", "Status", "Files", "Folders", "Messages",
                                             "Events", "Contacts", "Failed items", "Mostly"], data["per_user"]))
    if data["checks"]:
        parts.append("<h2>Every-file check</h2>" + table(["Finding", "Files"], sorted(data["checks"].items())))
    for key, name, why, header in SECTIONS:
        rows = data[key]
        parts.append(f"<h2>{e(name)} ({len(rows)})</h2><p>{e(why)}</p>" + (table(header, rows) if rows else "<p>None.</p>"))
        if rows:
            with open(os.path.join(out, f"{key}.csv"), "w", newline="", encoding="utf-8") as fh:
                csv.writer(fh).writerows([header] + rows)
    parts.append("<h2>Left in the old account</h2>" + table(["What", "Note"], data["left_behind"]))
    parts.append("<h2>Admin console: check by hand in both consoles</h2><p>Google exposes these to no API.</p>"
                 + table(["Area", "Check"], CHECK_BY_HAND))
    path = os.path.join(out, "index.html")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("".join(parts))
    return path


def admin_todo(target_domain: str, dns: bool) -> list[tuple[str, str, str]]:
    out = [("", "Final mail catch-up", "Run the DMS delta once more after cutover."),
           ("", "Old accounts", "Keep 2-4 weeks, then suspend; delete only when users confirm nothing is missing."),
           ("", "Duplicate copies", "See 'Copies of one outside file' below.")]
    if dns and target_domain:
        import mail_dns
        out += [(i["level"].upper(), f"Mail DNS: {i['title']}", i["detail"]) for i in mail_dns.assess(target_domain)
                if i["level"] != mail_dns.OK]
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--account-id", type=int)
    ap.add_argument("--out")
    ap.add_argument("--no-dns", action="store_true")
    a = ap.parse_args(argv)
    from config import Settings
    from db import MigrationDB
    s = Settings(account_id=a.account_id) if a.account_id else Settings()
    db = MigrationDB(s.db_path)
    out = a.out or os.path.join("logs", "reports", str(a.account_id or 0),
                                f"client-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}")
    data = collect(db.conn, s.target_domain)
    path = write(data, out, f"{s.source_domain} -> {s.target_domain}: migration report",
                 admin_todo(s.target_domain, not a.no_dns))
    print(path)
    for key, name, *_ in SECTIONS:
        print(f"  {name}: {len(data[key])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
