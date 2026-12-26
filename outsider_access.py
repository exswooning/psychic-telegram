"""Give each migrated user's NEW account access to what people outside the org shared with them (operator, 11 Dec 2026).

A run copies such files into the target (MIGRATE_EXTERNAL_SHARES) -- on designzgenius.com that was 313 GB for a 64 GB
pool, 44,000 files from one Gmail account. Instead, the source user, who already holds the share, adds their new
account to it with the same role (reader, commenter or writer) and no email: the file stays its owner's, and mail
links to it keep working for the new account. Only top-level items are granted -- a folder's grant covers what is in
it. An item the source user may not re-share (a viewer, or an owner who stopped editors sharing) is recorded
ASK_OWNER for the client report; Bitport never contacts the owner.

The one write it makes on the source is that grant, allowed by auth.allow_grants_to(target domain) and checked request
by request (auth.check_source_request). Refused for a government source. Dry run unless --apply. Ledger: item_type
`outsider_access`, status GRANTED / ASK_OWNER / FAILED.

  MIGRATION_DB=data/accounts/N/migration.db python outsider_access.py --account-id N [--user U ...] [--apply]
"""
import argparse
import collections
import json
import sys

FOLDER = "application/vnd.google-apps.folder"


def role_of(item: dict) -> str:
    caps = item.get("capabilities") or {}
    return "writer" if caps.get("canEdit") else "commenter" if caps.get("canComment") else "reader"


def list_items(drive) -> dict:
    """Every item visible to the user that the user does not own, by id."""
    import time
    items, token = {}, None
    while True:
        for n in range(5):      # 53,000 items is ~60 pages: one read timing out must not lose the listing
            try:
                resp = drive.files().list(
                    q="not 'me' in owners and trashed = false", pageSize=1000, pageToken=token, spaces="drive",
                    supportsAllDrives=True, includeItemsFromAllDrives=True,
                    fields="nextPageToken,files(id,name,mimeType,parents,driveId,webViewLink,size,owners(emailAddress),"
                           "capabilities(canShare,canEdit,canComment))").execute()
                break
            except (TimeoutError, OSError):
                if n == 4:
                    raise
                time.sleep(2 ** n)
        for f in resp.get("files", []):
            items[f["id"]] = f
        token = resp.get("nextPageToken")
        if not token:
            break
    return items


def tops(items: dict, source_domain: str, target_domain: str, org_drives=frozenset()) -> list[dict]:
    """Top-level items nobody in the source org (or the target) owns. A shared-drive item has no owner: it is an
    outsider's unless the drive is one of the org's own (`org_drives`, the source scan's)."""
    ours = {source_domain.lower(), target_domain.lower()}

    def outside(f):
        if f.get("driveId"):
            return f["driveId"] not in org_drives
        owners = [(o.get("emailAddress") or "").lower() for o in f.get("owners") or []]
        return bool(owners) and not any(o.rsplit("@", 1)[-1] in ours for o in owners)
    return [f for f in items.values() if outside(f) and not any(p in items for p in f.get("parents") or [])]


def outsider_items(drive, source_domain: str, target_domain: str, org_drives=frozenset()) -> list[dict]:
    return tops(list_items(drive), source_domain, target_domain, org_drives)


def subtree_bytes(items: dict, top_ids) -> dict:
    """Bytes under each top-level item (itself and everything visible below it)."""
    children = {}
    for f in items.values():
        for p in f.get("parents") or []:
            children.setdefault(p, []).append(f["id"])
    out = {}
    for t in top_ids:
        total, stack, seen = 0, [t], set()
        while stack:
            i = stack.pop()
            if i in seen:
                continue
            seen.add(i)
            total += int((items.get(i) or {}).get("size") or 0)
            stack.extend(children.get(i, ()))
        out[t] = total
    return out


def plan(top_items: list[dict], sizes: dict, grants_allowed: bool, free_bytes: float, done=frozenset(),
         opens=frozenset()):
    """(grant, link, copy, owed) for a user's top-level outsider items (operator, 11 Dec 2026): what the user may
    re-share is granted to the new account; what the new account can already open (shared by link: `opens`) gets a
    shortcut in its My Drive; the rest is copied, smallest first, while it fits in `free_bytes`; beyond that it is
    owed (more storage, or the owner shares it). Items already done (`done`) are left."""
    grant, link, fallback = [], [], []
    for f in top_items:
        if f["id"] in done:
            continue
        if grants_allowed and (f.get("capabilities") or {}).get("canShare"):
            grant.append(f)
        elif f["id"] in opens:
            link.append(f)
        else:
            fallback.append(f)
    copy, owed = [], []
    for f in sorted(fallback, key=lambda f: sizes.get(f["id"], 0)):
        if sizes.get(f["id"], 0) <= free_bytes:
            copy.append(f)
            free_bytes -= sizes.get(f["id"], 0)
        else:
            owed.append(f)
    return grant, link, copy, owed


def top_of(items: dict, fid: str) -> str:
    """The top-level visible ancestor of an item (itself when no parent is visible)."""
    seen = set()
    while fid not in seen:
        seen.add(fid)
        parent = next((p for p in (items.get(fid) or {}).get("parents") or [] if p in items), None)
        if parent is None:
            return fid
        fid = parent
    return fid


def redundant_copies(items: dict, top_ids, reachable, mapped: dict, protected=frozenset()) -> dict:
    """{top id: [target ids]} -- Bitport's copies of outsiders' items the new account can now open itself (its top is
    `reachable`: GRANTED, LINK_ACCESS, or opened by the target account), so the copies only take storage
    (designzgenius.com, 11 Dec 2026: ~7 GB of a 64 GB pool the mail still needed). Under a top, a copy a rewritten link points at
    (`protected`) stays, and so its folders do; the rest go. `mapped`: source id -> target id."""
    tops = set(top_ids)
    under = {}
    for sid in mapped:
        if sid in items:
            t = top_of(items, sid)
            if t in tops:
                under.setdefault(t, []).append(sid)
    out = {}
    for t, sids in under.items():
        if t in reachable:
            # A copy a rewritten link points at stays; the rest of the top's copies go one by one.
            keep = [s for s in sids if s in protected]
            out[t] = [mapped[s] for s in sids if s not in keep]
    return {t: v for t, v in out.items() if v}


def grant_user(auth, db, settings, source_user: str, target_user: str, apply: bool) -> collections.Counter:
    tally = collections.Counter()
    done = {r[0] for r in db.conn.execute("SELECT item_id FROM audit_log WHERE source_user=? AND item_type="
                                          "'outsider_access' AND status='GRANTED'", (source_user,))}
    drive = auth.source_drive(source_user)
    org_drives = {r[0] for r in db.conn.execute("SELECT drive_id FROM discovery_shared_drives")}
    for f in outsider_items(drive, settings.source_domain, settings.target_domain, org_drives):
        if f["id"] in done:
            tally["already granted"] += 1
            continue
        role = role_of(f)
        owner = ", ".join(o.get("emailAddress") or "" for o in f.get("owners") or []) or f"shared drive {f.get('driveId')}"
        what = {"owner": owner, "name": f.get("name"), "role": role, "folder": f.get("mimeType") == FOLDER,
                "link": f.get("webViewLink"), "grantee": target_user}
        if not (f.get("capabilities") or {}).get("canShare"):
            tally["ask owner"] += 1
            if apply:
                db.log_audit(source_user, f["id"], "outsider_access", "ASK_OWNER", json.dumps(what))
            continue
        tally[f"grant {role}"] += 1
        if not apply:
            continue
        try:
            drive.permissions().create(fileId=f["id"], sendNotificationEmail=False, supportsAllDrives=True,
                                       fields="id", body={"type": "user", "role": role,
                                                          "emailAddress": target_user}).execute()
            db.log_audit(source_user, f["id"], "outsider_access", "GRANTED", json.dumps(what))
            tally["granted"] += 1
        except Exception as exc:      # noqa: BLE001 - named per item; the owner's org may forbid outside shares
            db.log_audit(source_user, f["id"], "outsider_access", "FAILED", json.dumps({**what, "error": str(exc)[:300]}))
            tally["failed"] += 1
    return tally


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account-id", type=int, required=True)
    ap.add_argument("--user", action="append", help="source user (default: every user in the map)")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    import auth as auth_mod
    import domain_guard
    from config import Settings
    from db import MigrationDB
    st = Settings(account_id=args.account_id)
    if domain_guard.is_government(st.source_domain):
        print(f"REFUSED: {st.source_domain} is a government source; nothing is written to it")
        return 2
    db = MigrationDB(st.db_path)
    auth_mod.allow_grants_to(st.target_domain)
    auth = auth_mod.AuthManager(st)
    wanted = {u.lower() for u in args.user} if args.user else None
    for r in db.all_identities():
        if r["entity_type"] != "user" or (wanted and r["source_email"].lower() not in wanted):
            continue
        tally = grant_user(auth, db, st, r["source_email"], r["target_email"], args.apply)
        print(r["source_email"], "->", r["target_email"], json.dumps(dict(tally)), "" if args.apply else "(dry run)",
              flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
