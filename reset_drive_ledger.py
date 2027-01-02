"""
reset_drive_ledger.py
======================
Clear a user's Drive-specific resume state so migrate/delta will actually
re-copy files that reset_target.py's `--services drive` just deleted from
the target.

Why this exists
----------------
reset_target.py (and the seeder's reset_drive) only deletes the actual
Drive files on the target -- it never touches migration.db. The engine's
resumability is keyed off two things this script clears for exactly the
services asked for and nothing else:

  id_mapping     source_id -> target_id rows for type in (folder, file,
                 shortcut). drive_engine.py's `get_target_id` treats a
                 present row as "already copied" regardless of whether the
                 target_id it points at still exists -- so a wiped target
                 with stale mapping rows looks fully done and gets skipped.
  audit_log      the matching folder/file/shortcut rows, so a stale
                 SUCCESS entry does not linger next to files that no
                 longer exist.
  services_done  identity_map's per-service completed set (main.py's
                 `_already_done()` skips a user the moment `services <=
                 done`) -- 'drive' is removed from it so the next migrate/
                 delta run actually dispatches these users again.

Confirmed live: wiping the target's Drive files without this step still
left every successfully-migrated user showing status=DONE with drive in
their services_done set, so a follow-up `migrate --services drive` only
ever dispatched the two already-broken accounts and silently did nothing
for the other nine.

    python3 reset_drive_ledger.py --confirm-domain c.example.com --yes
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import Settings   # noqa: E402
from db import MigrationDB    # noqa: E402

# `acl` and `comment` belong here even though the original Drive reset
# omitted them. drive_engine writes both, and leaving them behind is why
# B4's 20,714 ACL failure rows survived a full wipe-and-reset and then
# showed up against B5 -- a run that had produced none of them. Nothing
# reads these rows to decide what to skip (acl_audit.py compares the two
# tenants live), so clearing them costs no resumability.
# `acl_pass` is the marker for an item whose sharing was started and not finished; it goes
# with the items it describes.
DRIVE_TYPES = ("folder", "file", "file_edited_twice", "shortcut", "acl", "comment", "comment_reply", "acl_pass", "links_pass",
               "form_link",
               # per-file decisions and evidence about the copies a reset removes: which
               # route/method copied it, a Google-flagged file, a source-tripwire change
               "source_change", "flagged_file", "method", "transfer_route", "fallback", "carried",
               "placement", "folder_shortcut", "incoming_share", "outsider_access", "limited_folder")

# The ledger row types each service owns. Everything the engine writes to
# id_mapping/audit_log has to appear here, or a reset leaves rows behind
# that the next run reads as "already migrated".
#
# The reason this is a table rather than just Drive: the target accounts
# were deleted and re-provisioned mid-project, which invalidated *every*
# service's mappings at once, not just Drive's. With only a Drive reset
# available, the ledger went on reporting gmail/calendar/chat as DONE for
# accounts that had been empty since the day they were recreated -- source
# 799 messages, target 0, status DONE.
#
# Taken from what each engine actually passes to record_mapping/log_audit,
# not from what the service is called: tasks_engine writes `task_list`, not
# `tasklist`, and gmail_engine writes `filter`, not `label`. A name that is
# merely plausible leaves its rows in place and the next run skips them.
# tests/test_reset_drive_ledger.py asserts this table against the engines.
SERVICE_TYPES: dict[str, tuple[str, ...]] = {
    "drive": DRIVE_TYPES,
    # link_rewrite rows are gmail's: one per message whose Drive links were
    # repointed. They must clear with the messages they describe, or a reset
    # leaves evidence of a rewrite for mail that is no longer there.
    # delegate: a mailbox delegation owed to a colleague with no target account yet.
    "gmail": ("message", "draft", "filter", "signature", "link_rewrite", "message_link",
              "link_repair", "link_pending", "thread", "delegate", "forwarding", "message_labels"),
    # subscription: a calendar the user follows, re-followed on the target;
    # calendar_subscription is the audit row of one that could not be.
    "calendar": ("event", "calendar", "calendar_acl", "subscription",
                 "calendar_subscription"),
    "chat": ("chat_space", "chat_message", "chat_member", "chat_thread"),
    "contacts": ("contact", "contact_group"),
    "tasks": ("task", "task_list"),
    # Groups are tenant-level, not per-user, so they are recorded against a
    # synthetic "groups" user -- but they still have to be resettable, or a
    # re-run finds every group already mapped and creates none.
    "groups": ("group", "group_member"),
}

# Per-service state that lives outside id_mapping/audit_log entirely.
#
# label_map translates source label ids to target label ids, and nothing in
# id_mapping references it -- so clearing gmail's rows without it left every
# user pointing at label ids belonging to target accounts that had been
# deleted. The next run then failed 77 message inserts with
# `HTTP 400 invalidArgument: Invalid label`, one per message carrying a user
# label, while reporting the rest as success.
SERVICE_SIDE_TABLES: dict[str, tuple[tuple[str, str], ...]] = {
    # service -> ((table, user_column), ...)
    "gmail": (("label_map", "source_user"), ("mail_link_files", "source_user")),
    # A calendar copied afresh carries no earlier version (lesson 163).
    "calendar": (("event_stamps", "source_user"),),
    # When the repair last checked this user's copied times: a reset Drive is copied
    # afresh, so its times are due a check again.
    # Objects the verifier could not read (verify_resilience): they describe items a Drive
    # reset declares gone, so they go with them.
    "drive": (("mtime_checks", "source_user"), ("verification_unverified", "source_user")),
    # A chat space this user's run claimed (db.claim): kept, the space it
    # names is gone from the ledger and no member's re-run would migrate it.
    "chat": (("tenant_claims", "owner"),),
}


# The mirror's markers each service owns (mirror.py). "drive%" covers the user's own
# Drive, the target feed the mirror reads for edits made on the mirror, and a shared
# drive's feed keyed to the same admin.
MIRROR_MARKERS: dict[str, tuple[str, ...]] = {
    "drive": ("drive%",), "gmail": ("gmail",), "calendar": ("calendar:%",),
    "contacts": ("contacts",), "tasks": ("tasks",),
}


def reset_service_ledger(db: MigrationDB, source_email: str,
                         services: tuple[str, ...] = ("drive",)) -> dict:
    """Clear resume state for the named services on one user.

    Deliberately narrow: only the row types the named services own, and only
    those services removed from `services_done`. Clearing more would discard
    a completed service's record and make the next run redo work that is
    genuinely on the target.
    """
    types: list[str] = []
    for svc in services:
        if svc not in SERVICE_TYPES:
            raise ValueError(f"unknown service {svc!r}; "
                             f"known: {', '.join(sorted(SERVICE_TYPES))}")
        types.extend(SERVICE_TYPES[svc])

    placeholders = ",".join("?" * len(types))
    with db.write() as conn:
        mapping_deleted = conn.execute(
            f"DELETE FROM id_mapping WHERE source_user=? AND type IN "
            f"({placeholders})", (source_email, *types)).rowcount
        audit_deleted = conn.execute(
            f"DELETE FROM audit_log WHERE source_user=? AND item_type IN "
            f"({placeholders})", (source_email, *types)).rowcount
        # audit_rollup holds the counts of SUCCESS rows already pruned out of
        # audit_log, and the audit_counts view sums both. Clearing audit_log
        # for these types while leaving the rollup would leave the view
        # reporting successes for work this reset just declared un-migrated
        # -- the same divergence in the opposite direction to the one
        # audit_rollup exists to prevent.
        audit_deleted += conn.execute(
            f"DELETE FROM audit_rollup WHERE source_user=? AND item_type IN "
            f"({placeholders})", (source_email, *types)).rowcount
        # The retry history of the same items: kept, it would describe attempts at
        # work this reset declares never done.
        conn.execute(f"DELETE FROM item_retries WHERE source_user=? AND item_type IN "
                     f"({placeholders})", (source_email, *types))
        side_deleted = 0
        for svc in services:
            for table, col in SERVICE_SIDE_TABLES.get(svc, ()):
                side_deleted += conn.execute(
                    f"DELETE FROM {table} WHERE {col}=?", (source_email,)).rowcount
        # The mirror's place in each change feed, and what it last wrote, describe items
        # this reset just declared gone: without clearing them the next cycle would read
        # on from an old marker against mappings that no longer exist. Cleared, the
        # service is re-baselined. By service, like user_verification below.
        for svc in services:
            for pattern in MIRROR_MARKERS.get(svc, ()):
                side_deleted += conn.execute(
                    "DELETE FROM mirror_marker WHERE source_user=? AND service LIKE ?",
                    (source_email, pattern)).rowcount
                side_deleted += conn.execute(
                    "DELETE FROM mirror_retry WHERE source_user=? AND service LIKE ?",
                    (source_email, pattern)).rowcount
        # Drafts, and the settings carried (db.setting_carried), are kept in the same table under their service's name:
        # kept past a reset, a setting would read as carried and the emptied account would never get it.
        for svc, which in (("drive", "item_id NOT LIKE 'draft:%' AND item_id NOT LIKE 'setting:%'"),
                           ("gmail", "(item_id LIKE 'draft:%' OR item_id LIKE 'setting:gmail:%')"),
                           *((svc, f"item_id LIKE 'setting:{svc}:%'") for svc in ("calendar", "contacts", "tasks"))):
            if svc in services:
                side_deleted += conn.execute(
                    f"DELETE FROM mirror_fingerprint WHERE source_user=? AND {which}", (source_email,)).rowcount
        # What the verifier last found describes items this reset just declared gone. By
        # service, unlike the tables above: another service's result is still true.
        side_deleted += conn.execute(
            f"DELETE FROM user_verification WHERE source_user=? AND service IN "
            f"({','.join('?' * len(services))})", (source_email, *services)).rowcount
        # And what its last whole check goes by (account_in_use.remember).
        side_deleted += conn.execute(
            f"DELETE FROM event_stamps WHERE source_user=? AND event_key IN "
            f"({','.join('?' * len(services))})", (source_email, *(f"checked:{s}" for s in services))).rowcount
        # These receipts/checkpoints describe the deleted target, not the next
        # migration. Optional tables may not exist in older ledgers. Preserve
        # other users/services and the rolling upload ledger (real Google quota).
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ("migration_item_receipts", "verification_repair_queue"):
            if table in tables:
                side_deleted += conn.execute(
                    f"DELETE FROM {table} WHERE source_user=? AND service IN "
                    f"({','.join('?' * len(services))})", (source_email, *services)).rowcount
        if "gmail" in services:
            for table in ("verification_mail_cache", "verification_mail_checkpoints",
                          "mail_reconciliation_items"):
                if table in tables:
                    side_deleted += conn.execute(
                        f"DELETE FROM {table} WHERE source_user=?", (source_email,)).rowcount
        # What repair quarantined or kept (`drive-duplicate`, `drive-backup`, ...) on the target just reset: kept, it
        # sent the next check after files that no longer exist (c10, incident #268, 23 Nov 2026).
        if "finding_repair_actions" in tables:
            for svc in services:
                side_deleted += conn.execute(
                    "DELETE FROM finding_repair_actions WHERE source_user=? AND service LIKE ?",
                    (source_email, svc + "%")).rowcount
        if "drive" in services and "comment_delivery_attempts" in tables:
            side_deleted += conn.execute(
                "DELETE FROM comment_delivery_attempts WHERE source_user=?", (source_email,)).rowcount
        if "parity_user" in tables:
            stages = (*services, *(("gmail-awaiting-dms",) if "gmail" in services else ()))
            side_deleted += conn.execute(
                f"DELETE FROM parity_user WHERE source_user=? AND stage IN "
                f"({','.join('?' * len(stages))})", (source_email, *stages)).rowcount
        # user_tally has no such per-service split -- one row combines every service into a
        # single countParity -- so any service being reset invalidates the whole row rather
        # than a slice of it.
        side_deleted += conn.execute(
            "DELETE FROM user_tally WHERE source_user=?", (source_email,)).rowcount
        row = conn.execute(
            "SELECT services_done FROM identity_map WHERE source_email=?",
            (source_email,)).fetchone()
        have = set((row["services_done"] or "").split(",")) if row else set()
        have.discard("")
        cleared = sorted(have & set(services))
        have -= set(services)

        # Clearing services_done is not enough on its own, and clearing it
        # to EMPTY actively makes things worse.
        #
        # main.py's _already_done() treats "status=DONE with an empty
        # services_done" as a pre-services_done ledger and skips the user
        # outright -- a deliberate back-compat fallback. So a reset that
        # emptied the set while leaving status=DONE turned a user that
        # would have been re-migrated into one that is skipped
        # unconditionally. Observed exactly once, on B6: 9 of 11 users
        # skipped, "dispatching 2 users", 0 files, and the benchmark
        # correctly failed with NOTHING MIGRATED.
        #
        # Only demote when nothing is left. A user who still has other
        # services done is legitimately DONE for those, and _already_done's
        # per-service check handles them correctly.
        status_reset = False
        if not have:
            # rowcount, not conn.total_changes -- the latter is cumulative
            # for the whole connection and would report True every time.
            cur = conn.execute(
                "UPDATE identity_map SET services_done=?, status=? "
                "WHERE source_email=? AND status='DONE'",
                ("", "PENDING", source_email))
            status_reset = cur.rowcount > 0
            if not status_reset:
                # Not DONE (PENDING/FAILED/RUNNING): leave status alone, but
                # still clear the service set.
                conn.execute(
                    "UPDATE identity_map SET services_done=? WHERE source_email=?",
                    ("", source_email))
        else:
            conn.execute(
                "UPDATE identity_map SET services_done=? WHERE source_email=?",
                (",".join(sorted(have)), source_email))
    # A same-process reset must not keep answering from the deleted map.
    # Invalidate only after commit; other users and services remain on disk.
    with db._cache_lock:
        db._mapping_cache.pop(source_email, None)
    return {"user": source_email, "id_mapping_rows": mapping_deleted,
            "audit_log_rows": audit_deleted,
            "side_table_rows": side_deleted,
            "cleared_services": cleared,
            "status_reset_to_pending": status_reset,
            # Kept so the original Drive-only callers keep reading the same
            # key they always did.
            "had_drive_marked_done": "drive" in cleared}


def reset_drive_ledger(db: MigrationDB, source_email: str) -> dict:
    """Drive-only reset. Retained as the name benchmark_run.py and the
    existing tests already call."""
    return reset_service_ledger(db, source_email, ("drive",))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Clear Drive resume state so a migrate/delta pass "
                    "actually re-copies files reset_target.py deleted.")
    ap.add_argument("--confirm-domain", required=True,
                    help="must match SOURCE_DOMAIN -- this operates on "
                         "source_email keys, always the source tenant's "
                         "identities regardless of which tenant's files "
                         "were actually deleted")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--user", action="append",
                    help="limit to specific source user(s); default is "
                         "every identity in the ledger")
    ap.add_argument("--services", default="drive",
                    help="comma-separated: drive,gmail,calendar,chat,"
                         "contacts,tasks. Reset exactly what was wiped on "
                         "the target -- resetting more makes the next run "
                         "redo work that is genuinely already there")
    args = ap.parse_args(argv)

    services = tuple(s.strip().lower() for s in args.services.split(",") if s.strip())
    unknown = [s for s in services if s not in SERVICE_TYPES]
    if unknown:
        sys.exit(f"unknown service(s): {', '.join(unknown)}. "
                 f"Known: {', '.join(sorted(SERVICE_TYPES))}")

    settings = Settings()
    domain = (settings.source_domain or "").strip().lower()
    if args.confirm_domain.strip().lower() != domain:
        sys.exit(f"REFUSING: --confirm-domain does not match SOURCE_DOMAIN "
                 f"{settings.source_domain!r}.")

    db = MigrationDB(settings.db_path)
    rows = [r for r in db.all_identities() if r["entity_type"] == "user"]
    if args.user:
        wanted = {u.lower() for u in args.user}
        rows = [r for r in rows if r["source_email"].lower() in wanted]
    if not rows:
        print("identity_map is empty (or --user matched nothing) — nothing to do.")
        return 1

    print(f"Clearing {'/'.join(services)} resume state for {len(rows)} user(s):")

    # Resetting the ledger without wiping the same service on the target
    # DUPLICATES data on the next run, silently.
    #
    # The engine answers "have I already migrated this?" from the ledger, not
    # by asking the target. gmail_engine's dedup guard is deliberately
    # retry-only ("nothing here changes the first attempt"), so a fresh
    # insert of a message that is already on the target simply inserts it
    # again. Measured here after several reset-and-rerun cycles: alice's
    # target held 938 messages against a 325-message source, with 360
    # Message-IDs appearing more than once and one appearing 19 times.
    #
    # benchmark_run.py gets this right because it always wipes and resets
    # together. Anyone calling this script by hand has to be told, because
    # nothing about the outcome looks wrong until you count.
    reversible = [s for s in services if s in ("drive", "gmail", "calendar", "chat")]
    if reversible:
        print()
        print("  NOTE: this clears the record of what was migrated, not the "
              "data itself.")
        print(f"  If {'/'.join(reversible)} data is still on the TARGET, the "
              f"next run will insert")
        print("  it a second time -- the engine dedups from this ledger, not "
              "by asking the target")
        print("  (gmail's own duplicate check only fires on retry, never on a "
              "first insert).")
        print("  Wipe the target for the same services first:")
        print(f"    python3 reset_target.py --confirm-domain <TARGET> "
              f"--services {','.join(reversible)}")
        print()

    if not args.yes:
        if input("Type the source domain to confirm: ").strip() != settings.source_domain:
            print("Aborted.")
            return 1

    print(f"  [0/{len(rows)}] users", flush=True)
    for n, r in enumerate(rows, 1):
        result = reset_service_ledger(db, r["source_email"], services)
        was = (f" (was marked done for {', '.join(result['cleared_services'])})"
               if result["cleared_services"] else "")
        side = (f", {result['side_table_rows']} label-map row(s)"
                if result["side_table_rows"] else "")
        demoted = (" [status DONE -> PENDING]"
                   if result.get("status_reset_to_pending") else "")
        print(f"  [{n}/{len(rows)}] {result['user']}: {result['id_mapping_rows']} mapping row(s), "
              f"{result['audit_log_rows']} audit row(s){side} cleared"
              f"{was}{demoted}")
    if "drive" in services and not args.user:
        # reset_target deletes the shared drives a migration made on a whole-tenant reset; their records go with
        # them, or the next run adds members to a drive that is gone (P3.7 run 8, 22 Nov 2026: 31 x 404).
        n = clear_shared_drive_records(db)
        print(f"  shared drives: {n} record(s) cleared")
    return 0


SHARED_DRIVE_TYPES = ("shared_drive", "shared_drive_member")


def clear_shared_drive_records(db: MigrationDB) -> int:
    """Every shared-drive mapping and audit row, whoever's they are; a moved drive (one id on both sides) is kept,
    as reset_target keeps the drive itself."""
    with db.write() as conn:
        n = conn.execute("DELETE FROM id_mapping WHERE type IN (?,?) AND target_id != source_id",
                         SHARED_DRIVE_TYPES).rowcount
        n += conn.execute("DELETE FROM audit_log WHERE item_type IN (?,?)", SHARED_DRIVE_TYPES).rowcount
    return n


if __name__ == "__main__":
    raise SystemExit(main())
