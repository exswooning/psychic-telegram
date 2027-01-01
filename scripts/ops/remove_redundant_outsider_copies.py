"""Permanently delete Bitport's copies of outsiders' items that the new account can now open itself (operator,
11 Dec 2026, designzgenius.com: ~7 GB of a 64 GB pool the mail still needed).

A copy goes only when ALL hold: the ledger maps it from an item someone outside the org owns; the item's top-level
share is GRANTED or LINK_ACCESS (outsider_access) or the target account opens it now; no rewritten email link points
at any copy under that top (mail_link_messages of link_rewrite SUCCESS); the copy is owned by the target account.
Permanent (the Trash counts against storage). The mapping is forgotten, so nothing points at it later; one ledger line
per top (`outsider_copy` REMOVED_REDUNDANT). Dry run unless --apply; --apply also needs --confirm-domain <target>.

  MIGRATION_DB=data/accounts/N/migration.db python scripts/ops/remove_redundant_outsider_copies.py --account-id N
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from verification_reads import status_of  # noqa: E402


def protected_ids(conn, user: str) -> set:
    """Source ids a rewritten email links to: their copies must stay."""
    out = set()
    for (fids,) in conn.execute(
            "SELECT m.file_ids FROM mail_link_messages m JOIN audit_log a ON a.source_user=m.source_user AND "
            "a.item_id=m.message_id AND a.item_type='link_rewrite' AND a.status='SUCCESS' WHERE m.source_user=?", (user,)):
        try:
            out |= set(json.loads(fids))
        except (ValueError, TypeError):
            out |= {f for f in str(fids or "").replace(";", ",").split(",") if f}
    return out


def call(req, tries: int = 5):
    """Execute with retries on timeouts and 5xx; None when the item is already gone (404) -- a rerun after an
    interruption finds copies it deleted but had not yet forgotten."""
    import time
    for n in range(tries):
        try:
            return req.execute()
        except Exception as exc:      # noqa: BLE001
            text = str(exc)
            if status_of(exc) == 404 or "File not found" in text:
                return None
            if n == tries - 1 or not any(k in text for k in ("timed out", "Timeout", " 500", " 502", " 503", "rateLimit",
                                                             "userRateLimit", "backendError", "Connection")):
                raise
            time.sleep(2 ** n)


def target_subtree(tgt, folder_id: str) -> set:
    """Every id under a target folder (lesson 25): deleting the folder deletes them all, including copies whose
    source item the source listing no longer shows -- their mappings must be forgotten too."""
    out, todo = set(), [folder_id]
    while todo:
        parent, token = todo.pop(), None
        while True:
            r = call(tgt.files().list(q=f"'{parent}' in parents and trashed = false", pageToken=token, pageSize=1000,
                                      fields="nextPageToken, files(id, mimeType)", supportsAllDrives=True,
                                      includeItemsFromAllDrives=True)) or {}
            for f in r.get("files", []):
                if f["id"] not in out:
                    out.add(f["id"])
                    if f.get("mimeType") == "application/vnd.google-apps.folder":
                        todo.append(f["id"])
            token = r.get("nextPageToken")
            if not token:
                break
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account-id", type=int, required=True)
    ap.add_argument("--user", action="append")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--confirm-domain", default="")
    args = ap.parse_args(argv)
    import domain_guard
    import outsider_access as oa
    from auth import AuthManager
    from config import Settings
    from db import MigrationDB
    st = Settings(account_id=args.account_id)
    if args.apply and args.confirm_domain.strip().lower() != (st.target_domain or "").lower():
        print(f"REFUSED: --apply needs --confirm-domain {st.target_domain}")
        return 2
    domain_guard.require_not_source(st.target_domain, st.source_domain)
    db = MigrationDB(st.db_path)
    auth = AuthManager(st)
    total = 0
    for r in db.all_identities():
        su, tu = r["source_email"], r["target_email"]
        if r["entity_type"] != "user" or (args.user and su not in args.user):
            continue
        src, tgt = auth.source_drive(su), auth.target_drive(tu)
        items = oa.list_items(src)
        tops = [f["id"] for f in oa.tops(items, st.source_domain, st.target_domain)]
        mapped = {s: t for s, t in db.conn.execute(
            "SELECT source_id, target_id FROM id_mapping WHERE source_user=? AND type IN ('file','folder')", (su,))
            if s in items}
        status = dict(db.conn.execute("SELECT item_id, status FROM audit_log WHERE source_user=? AND "
                                      "item_type='outsider_access'", (su,)).fetchall())
        reach = {t for t in tops if status.get(t) in ("GRANTED", "LINK_ACCESS")}
        for t in {oa.top_of(items, s) for s in mapped} - reach:
            try:
                if call(tgt.files().get(fileId=t, fields="id", supportsAllDrives=True)) is not None:
                    reach.add(t)
            except Exception:      # noqa: BLE001 - not open to the new account: its copy stays
                pass
        plan = oa.redundant_copies(items, tops, reach, mapped, protected_ids(db.conn, su))
        rev = {t: s for s, t in mapped.items()}
        # Bytes of the copies themselves (a top's subtree also holds what was never copied: PICTURES is 223 GB).
        sizes = {top: sum(int(items.get(rev.get(t), {}).get("size") or 0) for t in v) for top, v in plan.items()}
        gb = sum(sizes.values()) / 1e9
        total += sum(sizes.values())
        print(f"{su}: {len(plan)} top-level item(s), {sum(len(v) for v in plan.values())} copies, {gb:.1f} GB "
              f"{'removing' if args.apply else 'would remove'} (kept: {len(set(mapped) - {s for s in mapped if oa.top_of(items, s) in plan})} mapped outsider copies)",
              flush=True)
        if not args.apply:
            continue
        for top, copies in plan.items():
            gone = 0
            linked = protected_ids(db.conn, su)
            under_top = [s for s in mapped if oa.top_of(items, s) == top]
            # A folder's copy takes its contents with it -- only when no copy under it is linked from mail; otherwise
            # file by file, and the folders (holding the linked copies) stay.
            targets = ([mapped[top]] if top in mapped and not any(s in linked for s in under_top)
                       else [mapped[s] for s in under_top if s not in linked
                             and items.get(s, {}).get("mimeType") != "application/vnd.google-apps.folder"])
            whole = top in mapped and targets == [mapped[top]]
            inside = target_subtree(tgt, mapped[top]) if whole else set()      # read before the folder goes
            for tid in targets:
                f = call(tgt.files().get(fileId=tid, fields="id,ownedByMe", supportsAllDrives=True))
                if f is None:
                    gone += 1          # already deleted by an interrupted run
                    continue
                if not f.get("ownedByMe"):
                    continue
                call(tgt.files().delete(fileId=tid, supportsAllDrives=True))
                gone += 1
            under = [s for s in under_top if mapped[s] in targets or whole]
            if inside:      # copies under the deleted folder whose source the listing missed (lesson 25)
                under += [s for s, t in db.conn.execute(
                    "SELECT source_id, target_id FROM id_mapping WHERE source_user=? AND type IN ('file','folder')", (su,))
                    if s not in under and t in inside]
            with db.write() as conn:
                conn.executemany("DELETE FROM id_mapping WHERE source_user=? AND source_id=?", [(su, s) for s in under])
            # One line per forgotten copy, so the lost-mapping check (db.lost_drive_mappings) does not read it as lost
            # and reopen the user on every run (info@designzgenius.com, 12 Dec 2026).
            for s in under:
                kind = "folder" if items.get(s, {}).get("mimeType") == "application/vnd.google-apps.folder" else "file"
                db.log_audit(su, s, kind, "REMOVED_REDUNDANT", f"Bitport's copy removed: the new account opens {top}")
            db.log_audit(su, top, "outsider_copy", "REMOVED_REDUNDANT", json.dumps(
                {"copies": len(under), "deleted": gone, "bytes": sizes.get(top, 0), "why": status.get(top) or "opens"}))
    print(f"total {total / 1e9:.1f} GB", "removed" if args.apply else "(dry run)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
