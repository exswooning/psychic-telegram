"""Which users the DMS may take after a split run, and why any user is held back.

Split mode: the engine moves the mail that carries Drive links (rewritten) and leaves the rest to Google's
DMS, which runs AFTER. The DMS cannot rewrite anything, so a user is held back from it only when the DMS
could carry link mail across unrewritten -- never for anything else (operator, 13 Nov 2026):

- the user has not finished (RUNNING) or cannot receive mail yet (BLOCKED: waiting on a licence);
- a mail item the engine was meant to move failed and is not on the target;
- a source message the ledger has never seen (it arrived after the user's pass -- the source is live)
  carries a Drive link, or could not be read to prove it does not.

A user's status is NOT a reason: the migration marks every user DONE at the end, even one whose coverage
was incomplete, and a FAILED Drive item says nothing about mail. New mail without links is exactly what
the DMS is for, and its delta catches whatever arrives later. One held user never holds the rest.
"""
from __future__ import annotations

import base64
import re
from typing import Callable

DRIVE_LINK = re.compile(r"(?:drive|docs)\.google\.com", re.I)


def ledger_holds(conn) -> dict[str, str]:
    """Holds the ledger alone can see: unfinished users, and mail the engine failed to move."""
    from config import DMS_OWED_FAILURES
    from split_mail import DMS_BLOCK_NOTE
    holds: dict[str, str] = {}
    # A user the DMS check itself blocked can receive mail, and only the next import's check can release it --
    # held out of that import, it was never checked again (bob..erin, a. -> b., 18 Nov 2026).
    for user, status, done in conn.execute("SELECT source_email, status, COALESCE(services_done,'') FROM identity_map "
                                           "WHERE entity_type='user' AND status IN ('RUNNING', 'BLOCKED') "
                                           "AND COALESCE(notes,'') != ?", (DMS_BLOCK_NOTE,)):
        if status == "RUNNING" and "gmail" in done.split(","):
            continue        # its mail pass is over; a later pass (calendar, contacts, tasks) is what is running
        holds[user.lower()] = (f"status {status}: " +
                               ("its pass has not finished" if status == "RUNNING" else "it cannot receive mail yet"))
    # The same rows api_server._migration_progress counts as mailBlockingDms, per user.
    sql = ("SELECT a.source_user, COUNT(DISTINCT a.item_id) FROM audit_log a "
           "WHERE a.status LIKE 'FAILED%' AND a.item_type IN ('message','draft') "
           "AND EXISTS (SELECT 1 FROM identity_map m WHERE m.source_email = a.source_user) "
           "AND NOT EXISTS (SELECT 1 FROM id_mapping mp WHERE mp.source_user = a.source_user "
           "                AND mp.source_id = a.item_id AND mp.type = a.item_type) "
           + "".join(" AND COALESCE(a.error_message,'') NOT LIKE ?" for _ in DMS_OWED_FAILURES)
           + " GROUP BY a.source_user")
    for user, n in conn.execute(sql, tuple(f"%{m}%" for m in DMS_OWED_FAILURES)):
        holds.setdefault(user.lower(), f"{n} mail item(s) failed and are not on the target; "
                                       "the DMS would carry them unrewritten")
    return holds


def unknown_source_messages(gmail, conn, user: str) -> list[str]:
    """Source message ids (Spam and Trash included) the ledger knows nothing about: neither copied, nor
    deferred to the DMS, nor a draft. In practice: mail that arrived after the user's pass."""
    ids, token = [], None
    while True:
        page = gmail.users().messages().list(userId="me", maxResults=500, pageToken=token,
                                             includeSpamTrash=True).execute()
        ids += [m["id"] for m in page.get("messages", [])]
        token = page.get("nextPageToken")
        if not token:
            break
    known = {r[0] for r in conn.execute("SELECT source_id FROM id_mapping WHERE source_user=? "
                                        "AND type IN ('message','draft')", (user,))}
    known |= {r[0] for r in conn.execute("SELECT item_id FROM audit_log WHERE source_user=? "
                                         "AND item_type IN ('message','draft')", (user,))}
    return [i for i in ids if i not in known]


def risky(gmail, ids: list[str]) -> list[str]:
    """The ids that carry a Drive link, or could not be read (unread cannot be proven safe)."""
    out = []
    for i in ids:
        try:
            raw = gmail.users().messages().get(userId="me", id=i, format="raw").execute()["raw"]
            body = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "replace")
            if DRIVE_LINK.search(body):
                out.append(i)
        except Exception:      # noqa: BLE001 - an unreadable message holds its user
            out.append(i)
    return out


def no_mailbox(conn) -> dict[str, str]:
    """{user: why} for whose account in the old Workspace has no mailbox (any more). There is nothing the DMS could read, and
    nobody waits for them: one such person was held back at every catch-up, which ended with 2 and no check followed (lesson 316)."""
    from db import not_there
    return {who.lower(): "no mailbox in the old Workspace" for who, service in not_there(conn) if service == "gmail"}


def nothing_owed(conn, notes: dict[str, str]) -> dict[str, str]:
    """{user: why} for the users the DMS has nothing to carry for: no mailbox to read, or no mail deferred to it by a split run
    (config.DEFERRED_TO_DMS) and no new source mail since their pass (assess's notes). Left out of the
    import map: an import for a user whose mail the engine already moved adds second copies of what
    Google does not recognise as the same email (a. -> b., 17 Nov 2026: 2 per user, 5 users)."""
    from config import DEFERRED_TO_DMS
    owed = {r[0].lower() for r in conn.execute(
        "SELECT DISTINCT source_user FROM audit_log WHERE status=? AND item_type IN ('message','draft')",
        (DEFERRED_TO_DMS,))}
    out = no_mailbox(conn)
    for (user,) in conn.execute("SELECT source_email FROM identity_map WHERE entity_type='user' ORDER BY 1"):
        key = user.lower()
        if key not in owed and key not in notes and key not in out:
            out[key] = "nothing owed to the DMS: no deferred mail and no new mail since its pass"
    return out


LINK_LATER_NOTE = ("link mail goes by the DMS unrewritten (operator, 2 Dec 2026); dms_link_rewrite.py repairs it on the "
                   "target once the user's Drive has migrated")


def assess(conn, source_gmail: Callable[[str], object],
           link_mail_later: bool = False) -> tuple[dict[str, str], dict[str, str]]:
    """(held, notes) for every user in the ledger. `source_gmail(user)` returns a read-only Gmail client.

    `link_mail_later` (operator, 2 Dec 2026, a. -> b.: Drive is held to Google's ~750 GB a day, five days, and the DMS takes
    37 hours): the DMS carries every message now, link mail included, and dms_link_rewrite.py replaces each link email once its
    Drive is on the target. No mail pass runs first, so a user's RUNNING status is no reason to hold it, and no message is
    read to look for a link (231k raw reads); BLOCKED (cannot receive mail) and failed mail still hold."""
    off = no_mailbox(conn)
    held = {u: why for u, why in ledger_holds(conn).items() if u not in off}
    notes: dict[str, str] = {}
    if link_mail_later:
        held = {u: why for u, why in held.items() if not why.startswith("status RUNNING")}
        for (user,) in conn.execute("SELECT source_email FROM identity_map WHERE entity_type='user' ORDER BY 1"):
            if user.lower() not in held and user.lower() not in off:
                notes[user.lower()] = LINK_LATER_NOTE
        return held, notes
    for (user,) in conn.execute("SELECT source_email FROM identity_map WHERE entity_type='user' ORDER BY 1"):
        key = user.lower()
        if key in held or key in off:
            continue
        try:
            gmail = source_gmail(user)
            unknown = unknown_source_messages(gmail, conn, user)
            bad = risky(gmail, unknown) if unknown else []
        except Exception as exc:      # noqa: BLE001 - a check that cannot run holds the user
            held[key] = f"the source check could not run: {str(exc)[:160]}"
            continue
        if bad:
            held[key] = (f"{len(bad)} message(s) not on the target carry a Drive link or cannot be read: "
                         + ", ".join(bad[:5]))
        elif unknown:
            notes[key] = f"{len(unknown)} new message(s) since its pass, none with a Drive link: the DMS carries them"
    return held, notes
