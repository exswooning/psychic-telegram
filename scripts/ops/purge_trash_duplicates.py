"""Permanently delete the DMS's second copy of an email that sits in the Trash on both tenants.

The Gmail check lists these as "duplicates": the source email is in the Trash, the DMS imported it twice into
the target's Trash, the ledger maps one copy. Operator's word, 9 Dec 2026: delete them permanently.
Deletes ONLY the unmapped copy, and only when ALL hold: the source email is in the Trash, the target holds
exactly two copies of that Message-ID, exactly one is mapped to that source email, both copies are in the Trash,
and the copy to delete is the unrewritten source email while the kept copy is verified. Anything else is named and left. Target only. Dry run unless --apply; needs the full
mail scope on the target key (an ungranted scope refuses, never falls back to Trash). Each deletion is one
`dms_duplicate DELETED` ledger line. Run as the account: MIGRATION_DB=... python scripts/ops/purge_trash_duplicates.py
--account-id N [--user U ...] [--apply]."""
import argparse
import base64
import collections
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[min(2, len(Path(__file__).resolve().parents) - 1)]))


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
    receipt = db.conn.execute("SELECT status FROM migration_item_receipts WHERE source_user=? AND service='gmail' "
                              "AND source_id=? AND target_id=?", (source_user, sid, t1)).fetchone()
    if not (receipt and receipt[0] == "VERIFIED") and same(dec(raws["src"]), dec(raws["t1"]))[0] == "different":
        return "skip", "the kept copy is neither verified nor equal to the source", t2, sid
    return "delete", "", t2, sid


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--account-id", type=int, required=True)
    ap.add_argument("--user", action="append")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    import domain_guard
    import wipe_dms_mail
    from auth import AuthManager
    from config import Settings
    from db import MigrationDB
    from gmail_engine import GmailMigrator
    from verify_sample import compare_message
    st = Settings(account_id=args.account_id)
    db = MigrationDB(st.db_path)
    why = domain_guard.refuse_reason(st.target_domain, "reset")
    if why:
        print("REFUSED: " + why)
        return 2
    domain_guard.require_not_source(st.target_domain, st.source_domain)
    auth = AuthManager(st)
    ledger = {r["source_email"].lower(): r["target_email"] for r in db.all_identities() if r["entity_type"] == "user"}
    wanted = {u.lower() for u in args.user} if args.user else None
    tally = collections.Counter()
    for source_user, payload in db.conn.execute(
            "SELECT source_user, payload FROM user_verification WHERE service='gmail'").fetchall():
        if source_user.lower() not in ledger or (wanted and source_user.lower() not in wanted):
            continue
        res = json.loads(payload)
        res = res.get("result", res)
        dups = res.get("duplicates") or []
        if not dups:
            continue
        target = ledger[source_user.lower()]
        if domain_guard.protected_subject(target) or domain_guard.protected_subject(source_user):
            print(f"REFUSED: {source_user} is protected")
            return 2
        gm = GmailMigrator(auth, db, st, source_user, target)
        try:
            svc = wipe_dms_mail._client(st, target)
            for dup in dups:
                verdict, why, t2, sid = plan_user(gm, db, svc, source_user, dup, compare_message)
                tally[verdict] += 1
                if verdict == "skip":
                    tally["skip: " + why] += 1
                    print(f"SKIP   {source_user} {t2}: {why}", flush=True)
                    continue
                if args.apply:
                    gm.limiter.acquire()
                    gm._retry(lambda t=t2: svc.users().messages().delete(userId="me", id=t).execute())
                    db.log_audit(source_user, sid, "dms_duplicate", "DELETED",
                                 f"permanently deleted {t2}, the DMS's second Trash copy (operator, 9 Dec 2026)")
                    tally["deleted"] += 1
                print(f"{'DELETE' if args.apply else 'WOULD '} {source_user} {t2}", flush=True)
        except Exception as exc:        # noqa: BLE001 - a named failure, never silent; the next user goes on
            tally["errors"] += 1
            print(f"ERROR  {source_user}: {str(exc)[:160]}", flush=True)
    print("done", json.dumps(dict(tally)), "(dry run)" if not args.apply else "")
    return 0


if __name__ == "__main__":
    sys.exit(main())
