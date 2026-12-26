"""Delete every migrated user on the TARGET tenant, and invalidate the
ledger that described them.

The second half is the point. Deleting a Workspace user deletes their Drive
and Gmail, so every id_mapping row naming that user's items, and every
label_map row naming their labels, stops referring to anything. Nothing in
the ledger notices: it still reports the work as done, so the next run skips
all of it and reports success in seconds against an empty tenant.

That is not hypothetical. It happened on 2026-08-21, cost 210,456 files and
240,732 messages, and took a day to diagnose because three separate records
-- id_mapping, label_map, and identity_map.status -- each claimed the work
was finished and each had to be found separately. A tool that destroys the
target is the one piece of code that KNOWS the ledger just became fiction,
so it is the right place to say so.

Safety comes from reset_target.assert_sandbox: SANDBOX_MODE=true, an
explicit --confirm-domain that must match TARGET_DOMAIN, a PROTECTED_DOMAINS
deny list, and a refusal if target and source are the same domain. This adds
one more: the admin whose credentials are driving the deletion is never
deleted, because a run that removes its own operator cannot finish or be
undone.

Deleted Workspace users are restorable for 20 days, which is the only reason
this is a reasonable thing to automate at all.
"""
from __future__ import annotations

import argparse
import datetime
import logging
import sys

log = logging.getLogger("wipe_target")


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def deleted_user_count(directory) -> int:
    """How many previously-deleted users the tenant is still holding.

    Google keeps a deleted Workspace user restorable for 20 days, and it goes
    on consuming a slot in the domain user limit for that whole time. So a
    wipe does not return capacity -- it borrows against the next 20 days of
    it, and each cycle borrows again.

    Measured the hard way: three wipes of a 200-user tenant left 600 deleted
    accounts plus 172 live ones against the limit, and re-provisioning died
    at 172 with "Domain user limit reached. Start paid subscription." The
    tenant was then stuck with 29 users missing and no way to create them
    until the oldest deletions aged out.
    """
    n, token = 0, None
    while True:
        resp = directory.users().list(
            customer="my_customer", maxResults=200, pageToken=token,
            showDeleted=True,
            fields="nextPageToken,users(primaryEmail)").execute()
        n += len(resp.get("users", []))
        token = resp.get("nextPageToken")
        if not token:
            return n


def deletable_users(directory, admin_email: str, domain: str,
                    kept: list | None = None) -> list[str]:
    """Every user in the target domain except its administrators.

    Deleting the operator's own account mid-run leaves every remaining call
    unauthenticated and the tenant half-wiped with no way to finish or undo.
    That was the original reason, and it only ever protected the ONE admin
    whose credentials were driving the run.

    Every super-admin is kept now. A tenant's break-glass account is often
    not the one automation signs in as, and "delete everyone except whoever
    happens to be holding the keys right now" removes the account somebody
    reaches for when that key stops working. Deleting a super-admin is also
    the one deletion with no cheap undo: a Workspace address stays reserved
    for 20 days, so recreating it fails until it ages out.

    `kept` collects who was spared, so the caller can say so rather than
    leaving it to be inferred from a count that does not add up.
    """
    out: list[str] = []
    token = None
    driver = (admin_email or "").lower()
    while True:
        resp = directory.users().list(
            customer="my_customer", maxResults=200, pageToken=token,
            # isAdmin and isDelegatedAdmin, not just the address: an admin is
            # a property of the account, and the caller only knows one of them.
            fields=("nextPageToken,users(primaryEmail,isAdmin,"
                    "isDelegatedAdmin)")).execute()
        for u in resp.get("users", []):
            email = (u.get("primaryEmail") or "").lower()
            if not email.endswith("@" + domain.lower()):
                continue
            if email == driver or u.get("isAdmin") or u.get("isDelegatedAdmin"):
                if kept is not None:
                    kept.append(email)
                continue
            out.append(email)
        token = resp.get("nextPageToken")
        if not token:
            return sorted(out)


def delete_users(directory, emails: list[str], dry_run: bool = True,
                 on_progress=None) -> dict:
    """Delete each account.

    Reports rather than raises on a per-user failure: one undeletable
    account must not strand the rest of the tenant half-removed, which is a
    worse state than either finishing or not starting.
    """
    import domain_guard
    domain_guard.require_wipe_subjects(emails)
    stats: dict = {"deleted": 0, "failed": 0, "errors": [],
                   "deleted_users": [], "failed_users": []}
    for i, email in enumerate(emails, 1):
        if dry_run:
            stats["deleted"] += 1
            continue
        try:
            domain_guard.require_wipe_subjects([email])
            directory.users().delete(userKey=email).execute()
            stats["deleted"] += 1
            stats["deleted_users"].append(email)
        except Exception as exc:      # noqa: BLE001
            stats["failed"] += 1
            stats["failed_users"].append(email)
            if len(stats["errors"]) < 10:
                stats["errors"].append(f"{email}: {str(exc)[:120]}")
        if on_progress:
            on_progress(i, len(emails), email)
    return stats


# What the ledger concluded about the deleted accounts: verified identical,
# counted complete, a Chat space claimed as migrated, where the mirror read up
# to and what it last wrote. All of it describes objects that no longer exist.
DERIVED_PER_USER = ("user_verification", "user_tally", "tenant_claims",
                    "mirror_marker", "mirror_fingerprint", "mirror_retry")


def invalidate_ledger(db, dry_run: bool = True,
                      source_users: list[str] | None = None) -> dict:
    """Forget everything that named a target object, and reopen every user.

    Three records claimed the work was finished last time, and each had to
    be found separately, days apart:

      id_mapping    names target file/message ids   -> all dead
      label_map     names target label ids          -> all dead
      identity_map  status DONE, services_done set  -> user skipped entirely

    Cleared together here because they were invalidated together, by the
    same act, at the same instant. audit_log is deliberately kept: it is the
    record of what was attempted and when, and a tool that erases its own
    history cannot explain afterwards what it did.

    So is everything a check or a claim said about those accounts -- found
    live: after 299 deletions the One-to-one page still read "300 identical"
    from verification rows of the deleted mailboxes, the Tally page "300
    complete", and the Chat claims would have skipped every shared space on
    the next run as already migrated. Measurements of a tenant at a time
    (run_fidelity) and the mirror's record of cycles and decisions stay, like
    audit_log: they are history, not a claim about now.
    """
    # Keep the ledger's canonical key spelling; only the tenant-address lookup
    # below is case-folded. SQLite mapping keys are exact text values.
    users = sorted({(u or "").strip() for u in source_users or [] if u})
    scoped = source_users is not None
    if scoped and not users:
        return {"id_mapping": 0, "label_map": 0, "users_reopened": 0}
    where = (f" WHERE source_user IN ({','.join('?' for _ in users)})"
             if scoped else "")
    params = tuple(users) if scoped else ()
    identity_where = (f" WHERE status IS NOT NULL AND status != 'PENDING' "
                      f"AND source_email IN ({','.join('?' for _ in users)})"
                      if scoped else
                      " WHERE status IS NOT NULL AND status != 'PENDING'")
    identity_params = tuple(users) if scoped else ()
    counts = {
        "id_mapping": db.conn.execute(
            "SELECT COUNT(*) c FROM id_mapping" + where, params).fetchone()["c"],
        "label_map": db.conn.execute(
            "SELECT COUNT(*) c FROM label_map" + where, params).fetchone()["c"],
        "users_reopened": db.conn.execute(
            "SELECT COUNT(*) c FROM identity_map" + identity_where,
            identity_params).fetchone()["c"],
    }
    if dry_run:
        return counts
    with db.write() as conn:
        if scoped:
            conn.execute("DELETE FROM id_mapping" + where, params)
            conn.execute("DELETE FROM label_map" + where, params)
            for table in DERIVED_PER_USER:
                owner = "owner" if table == "tenant_claims" else "source_user"
                conn.execute(
                    f"DELETE FROM {table} WHERE {owner} IN "
                    f"({','.join('?' for _ in users)})", params)
            conn.execute(
                "UPDATE identity_map SET status='PENDING', services_done='', "
                f"status_at=? WHERE source_email IN ({','.join('?' for _ in users)})",
                (_now(), *users))
        else:
            conn.execute("DELETE FROM id_mapping")
            conn.execute("DELETE FROM label_map")
            for table in DERIVED_PER_USER:
                conn.execute(f"DELETE FROM {table}")
            conn.execute("UPDATE identity_map SET status='PENDING', "
                         "services_done='', status_at=?", (_now(),))
    db._mapping_cache.clear()
    db._mapping_cached_users.clear()
    return counts


def source_users_for_deleted(db, emails: list[str], side: str) -> list[str]:
    """Map deleted account addresses back to user ledger keys.

    A partial wipe must invalidate only users whose Workspace account was
    actually deleted. A failed deletion keeps that user's mappings usable for
    retry and for the operator to inspect.
    """
    addresses = sorted({(e or "").strip().lower() for e in emails if e})
    if not addresses:
        return []
    column = "source_email" if side == "source" else "target_email"
    rows = db.conn.execute(
        f"SELECT source_email FROM identity_map WHERE entity_type='user' "
        f"AND lower({column}) IN ({','.join('?' for _ in addresses)})",
        addresses).fetchall()
    return [r["source_email"] for r in rows]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="Delete every migrated user on the target tenant and "
                    "invalidate the ledger describing them.")
    p.add_argument("--account-id", type=int)
    p.add_argument("--side", choices=("source", "target"), default="target",
                   help="which tenant to empty. Defaults to target; source "
                        "destroys the corpus being migrated, which is only "
                        "ever right when reseeding under new usernames.")
    p.add_argument("--confirm-domain", required=True,
                   help="must match TARGET_DOMAIN exactly")
    p.add_argument("--apply", action="store_true",
                   help="actually delete (default: report only)")
    p.add_argument("--keep-ledger", action="store_true",
                   help="delete the accounts but leave the ledger alone -- "
                        "almost never right; the next run then skips "
                        "everything and reports success against an empty "
                        "tenant")
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    from auth import AuthManager
    from config import Settings
    from db import MigrationDB
    import reset_target

    settings = Settings(account_id=args.account_id)
    reset_target.assert_sandbox(settings, args.confirm_domain, args.side)

    # Which tenant is being emptied. Defaults to target, so every existing
    # caller and every existing script behaves exactly as before.
    #
    # --side source is for reseeding under different usernames: the old
    # accounts have to be gone, not merely emptied, or the new identity map
    # points at users that still exist with the old corpus attached.
    admin = (settings.source_admin if args.side == "source"
             else settings.target_admin)
    if args.side == "source":
        # The source's migrate key is read-only and the seed key holds no read-only migrate scope, so one token
        # for both (auth.directory) is refused on every source since separate_credentials (22 Nov 2026, a.).
        import separate_credentials
        from google.oauth2 import service_account
        from googleapiclient.discovery import build
        from config import DIRECTORY_WRITE_SCOPE
        key = separate_credentials.seed_key_path(settings)
        if not key:
            raise SystemExit("no seed key for this source: deleting its users needs one (run a seed setup first)")
        creds = service_account.Credentials.from_service_account_file(
            key, scopes=[DIRECTORY_WRITE_SCOPE], subject=admin)
        directory = build("admin", "directory_v1", credentials=creds, cache_discovery=False)
    else:
        directory = AuthManager(settings).directory(args.side, writable=True)
    domain = (settings.source_domain if args.side == "source"
              else settings.target_domain)
    kept: list[str] = []
    users = deletable_users(directory, admin, domain, kept=kept)

    print(f"{len(users)} user(s) would be deleted from {domain} ({args.side})")
    print(f"  admin(s) kept: {', '.join(sorted(set(kept))) or admin}")

    # Deleted users keep consuming the domain user limit for 20 days, so a
    # wipe borrows against future capacity rather than returning any. Said
    # before the deletion, because afterwards the only remedy is waiting.
    try:
        already = deleted_user_count(directory)
    except Exception as exc:      # noqa: BLE001
        already = None
        print(f"  could not count previously-deleted users: {str(exc)[:120]}")
    if already is not None:
        after = already + len(users)
        print(f"  already deleted and still held: {already:,}")
        print(f"  after this wipe, {after:,} deleted account(s) will occupy "
              f"domain-limit slots for up to 20 days")
        if already >= len(users):
            print()
            print("  WARNING: this tenant is already holding at least one "
                  "full wipe's worth of deleted accounts. Re-provisioning "
                  "after this wipe is likely to fail partway with "
                  "\"Domain user limit reached\", leaving users missing "
                  "and no way to create them until the oldest deletions age "
                  "out.")

    db = MigrationDB(settings.db_path)
    from db import split_refusal
    why = split_refusal(db, db.mail_overrides(), "wipe_target")
    if why:
        print(why)
        return 2
    try:
        if not args.apply:
            counts = invalidate_ledger(db, dry_run=True)
            print(f"  ledger rows that would be forgotten: "
                  f"{counts['id_mapping']:,} id_mapping, "
                  f"{counts['label_map']:,} label_map, "
                  f"{counts['users_reopened']:,} user(s) reopened")
            print()
            print("Nothing changed. Re-run with --apply.")
            return 1

        # [done/total] on stdout, for every account: the Jobs page turns it into
        # Progress and an ETA. It went to the log file every 25th account, so the
        # page showed "--" for the whole of a 299-account delete.
        print(f"  [0/{len(users)}] accounts deleted", flush=True)
        stats = delete_users(
            directory, users, dry_run=False,
            on_progress=lambda i, n, e: print(f"  [{i}/{n}] {e}", flush=True))
        print(f"deleted {stats['deleted']:,}, failed {stats['failed']:,}")
        for e in stats["errors"]:
            print("   ", e)

        if args.keep_ledger:
            print("ledger left alone (--keep-ledger). The next run will skip "
                  "everything it believes is already migrated.")
        else:
            source_users = source_users_for_deleted(
                db, stats["deleted_users"], args.side)
            counts = invalidate_ledger(
                db, dry_run=False, source_users=source_users)
            print(f"ledger invalidated for {len(source_users):,} successfully "
                  f"deleted user(s): {counts['id_mapping']:,} id_mapping and "
                  f"{counts['label_map']:,} label_map row(s) forgotten, "
                  f"{counts['users_reopened']:,} user(s) reopened. "
                  f"audit_log kept.")
        if stats["failed"]:
            print(f"{stats['failed']:,} account deletion(s) failed; their ledger "
                  "records were retained for retry and review.")
    finally:
        db.close()
    return 1 if args.apply and stats["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
