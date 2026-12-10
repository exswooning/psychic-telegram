"""The DMS's second copy of an email that sits in the Trash on both tenants, deleted permanently.

The Gmail check lists these as `duplicates`: the source email is in the Trash, the DMS imported it twice into the
target's Trash, the ledger maps one copy. Gmail does not de-duplicate a re-import in Spam or Trash. Operator, 9 Dec
2026: delete them permanently (375 on a. -> b., first by a hand-run script; now the repair after each Gmail check).
Deletes ONLY the unmapped copy, and only when ALL hold: the source email is in the Trash, the target holds exactly two
copies of that Message-ID, exactly one is mapped to that source email, both copies are in the Trash, the copy to
delete is the unrewritten source email and the kept copy is verified. Anything else is named and left. Target only;
needs the full mail scope on the target key (refused: reported, never a fallback to Trash). DMS_PURGE_TRASH_DUPLICATES=0
turns it off. Each deletion is one `dms_duplicate DELETED` ledger line.
"""
import base64
import os


def plan_user(gm, db, wipe_svc, source_user, dup, same):
    """('delete'|'skip', why, target_id, source_id) for one `duplicates` entry of the user's Gmail check."""
    t2, mid = dup["target"], dup["messageId"]
    if "TRASH" not in (dup.get("labels") or []):
        return "skip", "the listed copy is not in the Trash", t2, None
    gm.limiter.acquire()
    hits = gm._retry(lambda: wipe_svc.users().messages().list(
        userId="me", q=f"rfc822msgid:{mid}", includeSpamTrash=True, maxResults=5).execute()).get("messages", [])
    ids = {m["id"] for m in hits}
    if t2 not in ids or len(ids) != 2:
        return "skip", f"the target holds {len(ids)} copies, not two (or the listed one is gone)", t2, None
    (t1,) = ids - {t2}
    s1 = db.conn.execute("SELECT source_id FROM id_mapping WHERE source_user=? AND type='message' AND target_id=?",
                         (source_user, t1)).fetchone()
    if not s1 or db.conn.execute("SELECT 1 FROM id_mapping WHERE type='message' AND target_id=?", (t2,)).fetchone():
        return "skip", "the mapped copy is not the other one (or the listed copy is mapped)", t2, None
    sid = s1[0]
    gm.limiter.acquire()
    src_labels = gm._retry(lambda: gm.src.users().messages().get(
        userId="me", id=sid, format="minimal").execute()).get("labelIds") or []
    if "TRASH" not in src_labels:
        return "skip", "the source email is not in the Trash", t2, sid
    raws, labels = {}, {}
    for who, svc, mid_ in (("src", gm.src, sid), ("t1", wipe_svc, t1), ("t2", wipe_svc, t2)):
        gm.limiter.acquire()
        got = gm._retry(lambda svc=svc, mid_=mid_: svc.users().messages().get(
            userId="me", id=mid_, format="raw").execute())
        raws[who], labels[who] = got.get("raw", ""), got.get("labelIds") or []
    if "TRASH" not in labels["t1"] or "TRASH" not in labels["t2"]:
        return "skip", "a target copy is not in the Trash", t2, sid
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
        target = row[0]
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
