"""The DMS's second copy of an email that sits in the Trash on both tenants, deleted permanently.

The Gmail check lists these as `duplicates`: the source email is in the Trash, the DMS imported it twice into the
target's Trash, the ledger maps one copy. Gmail does not de-duplicate a re-import in Spam or Trash. Operator, 9 Dec
2026: delete them permanently (375 on a. -> b., first by a hand-run script; now the repair after each Gmail check).
Deletes ONLY the unmapped copy, and only when ALL hold: the source email is in the Trash, the target holds two or more
copies of that Message-ID, exactly one is mapped to that source email, the listed and the kept copy are in the Trash, the copy to
delete is the unrewritten source email and the kept copy is verified. Anything else is named and left. Target only;
needs the full mail scope on the target key (refused: reported, never a fallback to Trash). DMS_PURGE_TRASH_DUPLICATES=0
turns it off. Each deletion is one `dms_duplicate DELETED` ledger line.
"""
import base64
import re
import os

from verification_reads import status_of


# Spam is as hidden as the Trash: on a. -> b. the DMS imported 1,247 spam emails twice into the target's Spam (12 Dec).
HIDDEN = {"TRASH", "SPAM"}


def plan_user(gm, db, wipe_svc, source_user, dup, same):
    """('delete'|'skip', why, target_id, source_id) for one `duplicates` entry of the user's Gmail check."""
    t2, mid = dup["target"], dup["messageId"]
    if not HIDDEN & set(dup.get("labels") or []):
        return "skip", "the listed copy is not in the Trash or Spam", t2, None
    gm.limiter.acquire()
    hits = gm._retry(lambda: wipe_svc.users().messages().list(
        userId="me", q=f"rfc822msgid:{mid}", includeSpamTrash=True, maxResults=5).execute()).get("messages", [])
    ids = {m["id"] for m in hits}
    if t2 not in ids or len(ids) < 2:
        return "skip", f"the target holds {len(ids)} copies (or the listed one is gone)", t2, None
    # Each DMS run imports a Spam email again: 3 copies of one on b. after the P5.7 catch-up (13 Dec 2026). The one
    # copy the ledger maps is kept; every other copy is its own finding, deleted on its own pass through here.
    mapped = [(t, r[0]) for t in ids - {t2} for r in [db.conn.execute(
        "SELECT source_id FROM id_mapping WHERE source_user=? AND type='message' AND target_id=?",
        (source_user, t)).fetchone()] if r]
    if len(mapped) != 1 or db.conn.execute("SELECT 1 FROM id_mapping WHERE type='message' AND target_id=?",
                                           (t2,)).fetchone():
        return "skip", "not exactly one other copy is mapped (or the listed copy is mapped)", t2, None
    (t1, sid), = mapped
    gm.limiter.acquire()
    src_labels = gm._retry(lambda: gm.src.users().messages().get(
        userId="me", id=sid, format="minimal").execute()).get("labelIds") or []
    if not HIDDEN & set(src_labels):
        return "skip", "the source email is not in the Trash or Spam", t2, sid
    raws, labels = {}, {}
    for who, svc, mid_ in (("src", gm.src, sid), ("t1", wipe_svc, t1), ("t2", wipe_svc, t2)):
        gm.limiter.acquire()
        got = gm._retry(lambda svc=svc, mid_=mid_: svc.users().messages().get(
            userId="me", id=mid_, format="raw").execute())
        raws[who], labels[who] = got.get("raw", ""), got.get("labelIds") or []
    if not (HIDDEN & set(labels["t1"]) and HIDDEN & set(labels["t2"])):
        return "skip", "a target copy is not in the Trash or Spam", t2, sid
    dec = lambda r: base64.urlsafe_b64decode(r + "=" * (-len(r) % 4))  # noqa: E731
    # The copy to delete must be the source email itself (the DMS's unrewritten import): what it holds stays on
    # the source. The kept copy is the ledger's: proven by its receipt, or equal to the source when nothing was rewritten.
    if same(dec(raws["src"]), dec(raws["t2"]))[0] == "different":
        return "skip", "the listed copy is not the unrewritten source email", t2, sid
    try:
        receipt = db.conn.execute("SELECT status FROM migration_item_receipts WHERE source_user=? AND service='gmail' "
                                  "AND source_id=? AND target_id=?", (source_user, sid, t1)).fetchone()
    except Exception:      # noqa: BLE001 - no receipts table yet: nothing is proven, so the kept copy must equal the source
        receipt = None
    if not (receipt and receipt[0] == "VERIFIED") and same(dec(raws["src"]), dec(raws["t1"]))[0] == "different":
        return "skip", "the kept copy is neither verified nor equal to the source", t2, sid
    return "delete", "", t2, sid




def purge(auth, db, settings, source_user: str, dups: list[dict], apply: bool = True, client=None) -> dict:
    """Delete the qualifying copies among one user's `duplicates` findings. Never raises."""
    out = {"listed": len(dups), "deleted": 0, "skipped": {}, "errors": []}
    if os.getenv("DMS_PURGE_TRASH_DUPLICATES", "1") == "0" or not dups:
        return out
    import domain_guard
    from gmail_engine import GmailMigrator
    from verify_sample import compare_message
    try:
        domain_guard.require_not_source(settings.target_domain, settings.source_domain)
        row = db.conn.execute("SELECT target_email FROM identity_map WHERE source_email=?", (source_user,)).fetchone()
        if not row:
            out["errors"].append("user is not in this account's map")
            return out
        from db import mail_account
        target = mail_account(db, source_user, row[0])
        if client is None:
            import wipe_dms_mail
            client = wipe_dms_mail._client
        gm = GmailMigrator(auth, db, settings, source_user, target)
        svc = client(settings, target)
    except Exception as exc:      # noqa: BLE001 - an ungranted scope is an answer, not a crash
        out["errors"].append(str(exc)[:200])
        return out
    for dup in dups:
        try:
            verdict, why, t2, sid = plan_user(gm, db, svc, source_user, dup, compare_message)
            if verdict == "skip":
                out["skipped"][why] = out["skipped"].get(why, 0) + 1
                continue
            if apply and not settings.dry_run:
                gm.limiter.acquire()
                gm._retry(lambda t=t2: svc.users().messages().delete(userId="me", id=t).execute())
                db.log_audit(source_user, sid, "dms_duplicate", "DELETED",
                             f"permanently deleted {t2}, the DMS's second Trash copy (operator, 9 Dec 2026)")
                out["deleted"] += 1
        except Exception as exc:      # noqa: BLE001 - one email failing never stops the rest
            out["errors"].append(f"{dup.get('target')}: {str(exc)[:160]}")
    return out


_TRASHED = re.compile(r"trashed (\S+?),")
_KEPT_DRAFT = re.compile(r"kept the engine's draft (\S+?);")


def plan_trashed(gm, db, svc, source_user: str, kind: str, note: str):
    """('delete'|'skip', why, target_id) for one copy the reconcile already trashed (keep-one). Its equality was
    proven when it was trashed, and Gmail never changes a message's content after it is written, so what is left
    to prove is that nobody took it back (still in the Trash), the ledger does not map it, and the kept copy is there."""
    m = _TRASHED.search(note or "")
    if not m:
        return "skip", "the ledger line names no trashed copy", None
    t2 = m.group(1)
    if db.conn.execute("SELECT 1 FROM id_mapping WHERE target_id=?", (t2,)).fetchone():
        return "skip", "the trashed copy is mapped", t2
    gm.limiter.acquire()
    try:
        got = gm._retry(lambda: svc.users().messages().get(
            userId="me", id=t2, format="metadata", metadataHeaders=["Message-ID"]).execute())
    except Exception as exc:      # noqa: BLE001
        if status_of(exc) == 404 or "not found" in str(exc).lower():
            return "skip", "already gone", t2
        raise
    if not HIDDEN & set(got.get("labelIds") or []):
        # In Spam is as hidden as in the Trash: 520 trashed copies of spam mail read SPAM, not TRASH, by 11 Dec (a. -> b.).
        return "skip", "taken out of the Trash since", t2
    if kind == "dms_draft_duplicate":
        k = _KEPT_DRAFT.search(note)
        if not k or not db.conn.execute("SELECT 1 FROM id_mapping WHERE source_user=? AND type='draft' AND target_id=?",
                                        (source_user, k.group(1))).fetchone():
            return "skip", "the kept draft is not mapped", t2
        gm.limiter.acquire()
        gm._retry(lambda: svc.users().drafts().get(userId="me", id=k.group(1), format="minimal").execute())
        return "delete", "", t2
    mid = next((h["value"] for h in (got.get("payload") or {}).get("headers", []) if h["name"].lower() == "message-id"), "")
    if not mid:
        return "skip", "the trashed copy has no Message-ID", t2
    gm.limiter.acquire()
    hits = gm._retry(lambda: svc.users().messages().list(
        userId="me", q=f"rfc822msgid:{mid.strip('<>')}", includeSpamTrash=True, maxResults=10).execute()).get("messages", [])
    kept = [h["id"] for h in hits if h["id"] != t2 and db.conn.execute(
        "SELECT 1 FROM id_mapping WHERE source_user=? AND type='message' AND target_id=?", (source_user, h["id"])).fetchone()]
    if not kept:
        return "skip", "no mapped copy of it is left on the target", t2
    return "delete", "", t2


def purge_trashed(auth, db, settings, source_user: str, apply: bool = True, client=None) -> dict:
    """Permanently delete the copies the reconcile trashed for one user (`dms_duplicate` / `dms_draft_duplicate`
    TRASHED; operator, 11 Dec 2026: DMS duplicates are deleted, not left 30 days in the Trash). Never raises."""
    out = {"listed": 0, "deleted": 0, "skipped": {}, "errors": []}
    if os.getenv("DMS_PURGE_TRASH_DUPLICATES", "1") == "0":
        return out
    rows = db.conn.execute("SELECT item_id, item_type, error_message FROM audit_log WHERE source_user=? AND status='TRASHED' "
                           "AND item_type IN ('dms_duplicate','dms_draft_duplicate')", (source_user,)).fetchall()
    out["listed"] = len(rows)
    if not rows:
        return out
    import domain_guard
    from gmail_engine import GmailMigrator
    try:
        domain_guard.require_not_source(settings.target_domain, settings.source_domain)
        row = db.conn.execute("SELECT target_email FROM identity_map WHERE source_email=?", (source_user,)).fetchone()
        if not row:
            out["errors"].append("user is not in this account's map")
            return out
        if client is None:
            import wipe_dms_mail
            client = wipe_dms_mail._client
        from db import mail_account
        target = mail_account(db, source_user, row[0])
        gm = GmailMigrator(auth, db, settings, source_user, target)
        svc = client(settings, target)
    except Exception as exc:      # noqa: BLE001 - an ungranted scope is an answer, not a crash
        out["errors"].append(str(exc)[:200])
        return out
    for item_id, kind, note in rows:
        try:
            verdict, why, t2 = plan_trashed(gm, db, svc, source_user, kind, note)
            if verdict == "skip":
                out["skipped"][why] = out["skipped"].get(why, 0) + 1
                if why == "already gone" and apply and not settings.dry_run:
                    db.log_audit(source_user, item_id, kind, "GONE", f"{t2} is no longer on the target (was: {note})"[:500])
                continue
            if apply and not settings.dry_run:
                gm.limiter.acquire()
                gm._retry(lambda t=t2: svc.users().messages().delete(userId="me", id=t).execute())
                db.log_audit(source_user, item_id, kind, "DELETED",
                             f"permanently deleted {t2}, the DMS's duplicate the reconcile had trashed (operator, 11 Dec 2026)")
            out["deleted"] += 1
        except Exception as exc:      # noqa: BLE001 - one email failing never stops the rest
            out["errors"].append(f"{item_id}: {str(exc)[:160]}")
    return out
