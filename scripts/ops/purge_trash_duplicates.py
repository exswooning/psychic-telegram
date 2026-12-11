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
import collections
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[min(2, len(Path(__file__).resolve().parents) - 1)]))


from trash_duplicates import plan_user  # noqa: E402 - after the path insert


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--account-id", type=int, required=True)
    ap.add_argument("--user", action="append")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--trashed", action="store_true",
                    help="the copies the reconcile trashed (keep-one), from the ledger, instead of the check's findings")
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
    if args.trashed:
        from trash_duplicates import purge_trashed
        users = sorted(u for (u,) in db.conn.execute(
            "SELECT DISTINCT source_user FROM audit_log WHERE status='TRASHED' "
            "AND item_type IN ('dms_duplicate','dms_draft_duplicate')"))
        for u in users:
            if u.lower() not in ledger or (wanted and u.lower() not in wanted):
                continue
            if domain_guard.protected_subject(ledger[u.lower()]) or domain_guard.protected_subject(u):
                print(f"REFUSED: {u} is protected")
                return 2
            out = purge_trashed(auth, db, st, u, apply=args.apply)
            tally["listed"] += out["listed"]
            tally["deleted" if args.apply else "would delete"] += out["deleted"]
            tally["errors"] += len(out["errors"])
            for why, n in out["skipped"].items():
                tally["skip: " + why] += n
            print(u, json.dumps(out)[:300], flush=True)
        print("done", json.dumps(dict(tally)), "(dry run)" if not args.apply else "")
        return 0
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
