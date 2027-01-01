"""The migration map: who is in the move, what each person brings, what is shared, and what waits on whom.

Read from the account's ledger and its sign-in folder only -- no Google call -- so it is current after every sign-in
and every run. Built for the adminless route (each person signs in), where the gaps are people: a share with a
colleague lands only once Bitport knows their new address, and a group, shared drive or space is seen only through a
member who signed in. It reads the same for an admin-route migration, minus the sign-in column.
"""
from __future__ import annotations

import collections
import os

import people_left
import user_signin

# What one person's sign-in cannot reach, whatever is built (config.USER_AUTH_OFF says which passes are off).
CANNOT_MOVE = {
    "migrate_keep": "Keep notes (Google lets only an admin read them; each person can export them with Takeout)",
    "migrate_resources": "Rooms and resources (organisation settings; set up by hand on the new tenant)",
    "migrate_sso": "Single sign-on settings (organisation settings)",
    "migrate_shared_contacts": "The organisation's shared contacts",
    "migrate_form_links": "Forms re-linked to their response Sheets",
}
MOVED_KINDS = ("file", "folder", "message", "event", "contact", "task", "shared_drive")
WAIT_KINDS = {"acl": "file shares", "calendar_acl": "calendar shares", "group_member": "group memberships"}


def _grantee(item_type: str, item_id: str) -> str:
    return (item_id.rsplit(":", 1)[-1] if ":" in item_id else item_id).strip().lower()


def build(conn, source_domain: str, adminless: bool, token_dir: str = "") -> dict:
    src = (source_domain or "").lower()
    signed = set()
    if adminless and token_dir and os.path.isdir(token_dir):
        signed = {n[:-5].lower() for n in os.listdir(token_dir) if n.endswith(".json")}
    users = {s.lower(): (t, st, notes or "", kind) for s, t, st, notes, kind in conn.execute(
        "SELECT source_email, target_email, status, notes, entity_type FROM identity_map WHERE entity_type IN ('user','left')")}
    # With an administrator these are only people's other addresses (people_left).
    colleagues = dict(conn.execute("SELECT lower(source_email), target_email FROM colleague_map")) if adminless else {}

    moved: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for u, ty, n in conn.execute(f"SELECT lower(source_user), type, COUNT(*) FROM id_mapping WHERE type IN "
                                 f"({','.join('?' * len(MOVED_KINDS))}) GROUP BY 1, 2", MOVED_KINDS):
        moved[u][ty] = n
    found = {u.lower(): {"files": f, "messages": m} for u, f, m in conn.execute(
        "SELECT source_user, file_count, messages_total FROM discovery d WHERE scanned_at = "
        "(SELECT MAX(scanned_at) FROM discovery WHERE source_user = d.source_user)")}

    # Shares and memberships held back for want of the person's new address; dropped once a later row succeeded.
    done = {(t, i) for t, i in conn.execute(
        f"SELECT item_type, item_id FROM audit_log WHERE status='SUCCESS' AND item_type IN "
        f"({','.join('?' * len(WAIT_KINDS))})", tuple(WAIT_KINDS))}
    waiting: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for t, i in set(conn.execute(
            f"SELECT item_type, item_id FROM audit_log WHERE status='SKIPPED_UNMAPPED_IDENTITY' AND item_type IN "
            f"({','.join('?' * len(WAIT_KINDS))})", tuple(WAIT_KINDS))):
        if (t, i) not in done:
            waiting[_grantee(t, i)][WAIT_KINDS[t]] += 1

    def status(email: str) -> str:
        u = users.get(email)
        if u and u[3] == "left" and people_left.ACCOUNT in u[2]:
            return "left out: their account is gone or switched off"
        if adminless:
            if email in signed:
                return "signed in"
            if u and ("invalid_grant" in u[2] or user_signin.AGAIN in u[2]):
                return "sign-in withdrawn"
            return "colleague, not signed in" if email in colleagues or email.endswith("@" + src) else "outside"
        return "in the migration" if u else ("outside" if src and not email.endswith("@" + src) else "not in the migration")

    people = []
    for email in sorted(set(users) | signed | set(colleagues) | set(waiting)):
        target = (users.get(email) or (None,))[0] or colleagues.get(email)
        w = waiting.get(email, collections.Counter())
        people.append({"source": email, "target": target, "status": status(email),
                       "moved": dict(moved.get(email, {})), "found": found.get(email),
                       "result": (users.get(email) or (None, None))[1],
                       "waitingOnThem": dict(w), "waitingTotal": sum(w.values()),
                       # A held share lands on the next run once the address is known; otherwise it is owed.
                       "waitingLands": "next run" if target else ("owed" if w else None)})

    shared = [{"kind": "shared drive", "source": sid, "target": tid, "via": u, "detail": d}
              for u, sid, tid, d in conn.execute(
                  "SELECT m.source_user, m.source_id, m.target_id, a.error_message FROM id_mapping m LEFT JOIN "
                  "audit_log a ON a.item_type='shared_drive' AND a.item_id=m.source_id AND a.status='SUCCESS' "
                  "WHERE m.type='shared_drive' GROUP BY m.source_id")]
    shared += [{"kind": "group", "source": s, "target": t, "via": None, "detail": None} for s, t in conn.execute(
        "SELECT source_id, target_id FROM id_mapping WHERE type='group'")]

    from config import USER_AUTH_OFF
    by = collections.Counter(p["status"] for p in people)
    return {"adminless": adminless, "people": people, "shared": shared,
            "cannotMove": [CANNOT_MOVE[k] for k in USER_AUTH_OFF if k in CANNOT_MOVE] if adminless else [],
            "summary": {"people": len(people), "byStatus": dict(by),
                        "waitingItems": sum(p["waitingTotal"] for p in people),
                        "waitingOnPeople": sum(1 for p in people if p["waitingTotal"]),
                        "shared": len(shared)}}


if __name__ == "__main__":
    import json
    import sqlite3
    import sys

    from config import Settings
    s = Settings(account_id=int(sys.argv[1]))
    with sqlite3.connect(f"file:{s.db_path}?mode=ro", uri=True) as c:
        print(json.dumps(build(c, s.source_domain, s.source_auth == "user", s.user_token_dir)["summary"], indent=1))
