"""Find the failure families a run leaves behind, and fix the fixable ones.

A finished migration's failure count is not one number. On a live 201-user
run it was 119,600, and the three causes behind it needed three different
responses:

  55,807  ACL grants refused because the grantee "has no Google account" --
          recorded during a 21-minute window when the target accounts had
          been deleted. The accounts exist now. Dead records describing a
          state that no longer holds.
  27,597  ACL grants refused for quota. Precedent says most landed and only
          the response was throttled: a previous reconcile resolved 124,303
          of 127,852 as already present on the target.
  32,967  Gmail messages rejected as "Invalid label", because label_map
          pointed at label ids in a mailbox that had been recreated.

Only the middle one needs the network. The first is answerable from the
ledger and the accounts, and the third is repaired at its source in
gmail_engine.sync_labels() -- listed here so a report names it rather than
leaving 33,000 failures looking permanent.

Nothing here deletes an audit row. A resolved failure is marked resolved,
which keeps the record of what happened and why it stopped mattering.
"""
from __future__ import annotations

import os
import json

import copy
import sys
import logging

from pagination import every_permission
from verification_reads import status_of
from db import not_there

log = logging.getLogger("repair")

# The grantee-missing 400 is quoted verbatim by Drive. Matched on the stable
# fragment only: Drive writes "no Google accountS ... these email addressES"
# for several grantees and "no Google account ... this email address" for
# one, and a pattern written from a single observed message caught the
# plural alone -- leaving 2,900 rows of the same cause in "unclassified",
# where they read as an unknown problem rather than a known one.
NO_ACCOUNT = "no Google account"
QUOTA = "Quota exceeded"
INVALID_LABEL = "Invalid label"
# "Request had insufficient authentication scopes" on a copy. The token is
# short a scope for a moment after a delegation change, not permanently: 77
# files failed this way on one run while the identical copy succeeded on the
# next. Retried on its own budget (resilience.SCOPE_RETRY_BUDGET) rather than
# the standard ladder, which gave up after six attempts.
SCOPE_403 = "insufficient authentication scopes"
# "Active session is invalid" -- the impersonation session, not the item.
SESSION_INVALID = "Active session is invalid"
# Drive-level roles applied as a per-file ACL. Permanent and structural, not
# a stumble: organizer/fileOrganizer only exist on shared drives, so the
# grant can never succeed on a My Drive file. drive_engine skips these now,
# which means every surviving row is history from before that guard. They
# were the whole of this tenant's failure list and matched no family, so 32
# failures read as 32 unknown problems.
ORGANIZER_ROLE = "organizerOnNonTeamDriveNotSupported"
# Google's own backend, briefly. "Authentication backend unavailable" behind
# a 503 is the one thing in this list a retry actually fixes.
BACKEND_5XX = "backendError"
CONTACT_DUPLICATE_NAMES = "more than one person.names per source"

# Whether re-running could change the outcome. The point of the split is
# that "32 failures" and "1 worth retrying, 31 that cannot move" are very
# different instructions, and only the second one is actionable.
RETRYABLE_FAMILIES = {"acl_quota", "drive_scope_403", "auth_session_invalid",
                      "gmail_invalid_label", "transient_backend", "drive_stragglers",
                      "shared_drives", "owed_shares", "contacts_duplicate_names"}

# A shared drive whose create failed and that still has no mapping -- the whole
# drive (members and contents) is missing on the target. Tenant-level, so NOT
# corpus-scoped by user the way survey()'s n() is: the row belongs to the admin.
# Live: SEEDED-SD-10's create hit a 409 "requestId has already been used" on a
# transport resend, no drive resulted, and nothing ever tried it again.
_UNMAPPED_FAILED_SHARED_DRIVES = (
    "SELECT DISTINCT a.item_id FROM audit_log a WHERE a.status='FAILED' "
    "AND a.item_type='shared_drive' AND NOT EXISTS (SELECT 1 FROM id_mapping m "
    "WHERE m.source_id = a.item_id AND m.type = 'shared_drive')")

# A file/folder/shortcut that permanently failed its copy -- not 'acl' (a grant
# failure, handled separately: the file and its mapping already exist) and not
# 'user' (the whole user errored, which demote_false_done/resolve_users handle).
DRIVE_STRAGGLER_TYPES = ("file", "folder", "shortcut")


def survey(db) -> dict:
    """Count the failure families without touching the network."""
    # Corpus-scoped: audit_log keeps a previous run's FAILED rows for users
    # deleted in a reseed, and counting them made a clean run's survey read
    # "4 failures, 2 impersonation-session-invalid" against people who no
    # longer exist. Only rows whose user is still in identity_map count --
    # UNLESS there is no corpus at all (a bare ledger), where scoping to an
    # empty set would hide every failure, so all of them count instead.
    def n(where: str, params=()) -> int:
        return db.conn.execute(
            f"SELECT COUNT(*) c FROM audit_log a WHERE a.status='FAILED' AND {where} "
            "AND (NOT EXISTS (SELECT 1 FROM identity_map) "
            "     OR EXISTS (SELECT 1 FROM identity_map m "
            "                WHERE m.source_email = a.source_user))",
            params).fetchone()["c"]

    return {
        "total": n("1=1"),
        "false_done": db.conn.execute(
            """SELECT COUNT(*) c FROM identity_map i
                WHERE i.status = 'DONE'
                  AND NOT EXISTS (SELECT 1 FROM id_mapping m
                                   WHERE m.source_user = i.source_email)
                  AND EXISTS (SELECT 1 FROM audit_log a
                               WHERE a.source_user = i.source_email
                                 AND a.status = 'FAILED')""").fetchone()["c"],
        "user_stale": len(stale_user_failures(db)),
        "shared_drives": len(db.conn.execute(_UNMAPPED_FAILED_SHARED_DRIVES).fetchall()),
        "acl_no_account": n("item_type='acl' AND error_message LIKE ?",
                            (f"%{NO_ACCOUNT}%",)),
        "acl_quota": n("item_type='acl' AND error_message LIKE ?",
                       (f"%{QUOTA}%",)),
        "gmail_invalid_label": n("item_type='message' AND error_message LIKE ?",
                                 (f"%{INVALID_LABEL}%",)),
        "drive_scope_403": n("item_type='file' AND error_message LIKE ?",
                             (f"%{SCOPE_403}%",)),
        "auth_session_invalid": n("error_message LIKE ?",
                                  (f"%{SESSION_INVALID}%",)),
        "acl_organizer_role": n("error_message LIKE ?", (f"%{ORGANIZER_ROLE}%",)),
        "transient_backend": n("error_message LIKE ?", (f"%{BACKEND_5XX}%",)),
        # People rejects a contact with multiple name values after source
        # metadata is stripped. The contact is guaranteed not to have been
        # created, so this exact validation error is safe to retry after the
        # write body is normalized.
        "contacts_duplicate_names": n(
            "item_type='contact' AND error_message LIKE ?",
            (f"%{CONTACT_DUPLICATE_NAMES}%",)),
        # NOT the two patterns above: those are file-type failures too, and already
        # counted under their own, more specific family -- counting them again here
        # would inflate triage()'s "retryable" total by double-counting the same rows.
        "drive_stragglers": n(
            f"item_type IN ({','.join('?' for _ in DRIVE_STRAGGLER_TYPES)}) "
            "AND error_message NOT LIKE ? AND error_message NOT LIKE ?",
            (*DRIVE_STRAGGLER_TYPES, f"%{SCOPE_403}%", f"%{BACKEND_5XX}%")),
        # Not FAILED: a file that landed but whose sharing never ran (an interrupted
        # run). Nothing else counts it, and only a Drive walk over the file finishes it.
        "owed_shares": len(pending_share_users(db)),
    }


def resolve_gmail_source_gone(db, apply: bool = False, users: set[str] | None = None) -> dict:
    """Replace a failed Gmail raw read with a durable SOURCE_GONE record.

    A 404 from the source raw-read path means Gmail listed a message that was
    deleted before the migration fetched it. There is no content to retry.
    """
    import known_issues

    rows = db.conn.execute(
        "SELECT source_user,item_id,item_type,error_message FROM audit_log "
        "WHERE status='FAILED' AND item_type='message' ORDER BY source_user,item_id").fetchall()
    gone = [r for r in rows if (users is None or r["source_user"] in users)
            and known_issues.classify_failure(r["item_type"], r["error_message"] or "") == "gmail.source_gone"]
    out = {"candidates": len(gone), "recorded": 0, "items": [
        {"source_user": r["source_user"], "item_id": r["item_id"]} for r in gone[:20]]}
    if not apply:
        return out
    for row in gone:
        db.log_audit(row["source_user"], row["item_id"], "message", "SOURCE_GONE",
                     "Source message returned HTTP 404 after listing; recorded as gone, not failed")
        out["recorded"] += 1
    return out


def run_failure_review(db, sample_limit: int = 5) -> list[dict]:
    """Group current nonautomatic run failures by kind and show the person's next step."""
    import known_issues

    rows = db.conn.execute(
        "SELECT a.source_user,a.item_id,a.item_type,a.error_message FROM audit_log a "
        "WHERE a.status='FAILED' AND (NOT EXISTS (SELECT 1 FROM identity_map) "
        "OR EXISTS (SELECT 1 FROM identity_map m WHERE m.source_email=a.source_user)) "
        "ORDER BY a.source_user,a.item_type,a.item_id").fetchall()
    grouped = {}
    for row in rows:
        kind = known_issues.classify_failure(row["item_type"], row["error_message"] or "")
        spec = known_issues.RUN_BY_ID.get(kind)
        if not spec or spec[6]:
            continue
        group = grouped.setdefault(kind, {"id": kind, "title": spec[3], "cause": spec[4],
            "nextStep": spec[5], "open": 0, "samples": []})
        group["open"] += 1
        if len(group["samples"]) < sample_limit:
            group["samples"].append({"source_user": row["source_user"], "item_id": row["item_id"],
                                     "item_type": row["item_type"]})
    return sorted(grouped.values(), key=lambda item: (-item["open"], item["id"]))


def retry_failed_contact_names(auth, db, settings, apply: bool = False,
                               users: set[str] | None = None) -> dict:
    """Retry only contacts rejected for multiple names on one People source.

    Google returned a permanent 400 before creating these contacts, so they
    cannot already exist from the failed request. The normalized contact
    writer keeps the preferred structured name and carries alternate names
    into nicknames. Other contact failures remain untouched for review.
    """
    where_user = ""
    params: list = [f"%{CONTACT_DUPLICATE_NAMES}%"]
    if users:
        marks = ",".join("?" for _ in users)
        where_user = f" AND a.source_user IN ({marks})"
        params.extend(sorted(users))
    rows = db.conn.execute(
        "SELECT a.source_user, a.item_id FROM audit_log a "
        "WHERE a.status='FAILED' AND a.item_type='contact' "
        "AND a.error_message LIKE ?" + where_user +
        " AND NOT EXISTS (SELECT 1 FROM id_mapping m WHERE m.source_user=a.source_user "
        "AND m.source_id=a.item_id AND m.type='contact') "
        "ORDER BY a.source_user, a.item_id", tuple(params)).fetchall()
    out = {"candidates": len(rows), "retried": 0, "repaired": 0,
           "remaining": 0, "errors": []}
    if not apply or not rows:
        return out

    targets = dict(db.conn.execute(
        "SELECT source_email, target_email FROM identity_map").fetchall())
    migrators = {}
    group_maps = {}
    import contacts_engine
    for row in rows:
        source_user, source_id = row["source_user"], row["item_id"]
        target_user = targets.get(source_user)
        if not target_user:
            out["remaining"] += 1
            out["errors"].append(f"{source_user}: no target account mapping")
            continue
        try:
            migrator = migrators.get(source_user)
            if migrator is None:
                migrator = contacts_engine.ContactsMigrator(
                    auth, db, settings, source_user, target_user)
                migrators[source_user] = migrator
                group_maps[source_user] = migrator._migrate_groups()
            person = migrator._retry(lambda rid=source_id, m=migrator: m.src.people().get(
                resourceName=rid, personFields=contacts_engine.PERSON_FIELDS).execute(),
                label="repair.contacts.get")
            migrator._migrate_contact(person, group_maps[source_user])
            out["retried"] += 1
            if db.get_target_id(source_user, source_id, "contact"):
                out["repaired"] += 1
            else:
                out["remaining"] += 1
        except Exception as exc:      # noqa: BLE001 - one failed contact must not stop the repair
            out["remaining"] += 1
            out["errors"].append(f"{source_user} {source_id}: {str(exc)[:160]}")
    return out


def repairable_mail_item(i: dict) -> bool:
    """A message the check found not copied that the engine can deliver now. ONE rule, used by the repair
    itself and by verification_repairs.scoped_repair to decide whether to run it: they had drifted apart,
    so info@'s 168 messages held by the since-fixed 404 link check (30 Oct) never triggered the repair that
    was written for them (found 7 Nov 2026).

    NOT "Unresolved Drive link mapping": that link's owner is not migrated yet, and delivering now would
    leave it pointing at the source."""
    err = i.get("error", "") or ""
    # This conflict appears in both FAILED audit rows and the verification
    # queue. Retrying it via missing-mail recovery cannot resolve the existing
    # target content, and may try to create a second copy. Keep it for the
    # explicit needs-person path in known_issues.RUN_KINDS.
    import known_issues
    if ("existing destination message-id has different content" in err.lower()
            or known_issues.classify_failure(i.get("type", ""), err) == "gmail.reset_leftover"):
        return False
    return i.get("type") == "message" and (
        i.get("status") == "UNMAPPED_SOURCE" or "Missing Message-ID" in err
        or "Existing destination Message-ID" in err or "Split classification incomplete" in err
        # Held by a link check since fixed: a 404 link (e1a935f) or a bounce with no text part (d047c9a).
        or "Pre-delivery link scan: HTTP 404" in err or "Multipart body has no readable parts" in err)


def repair_verified_missing_mail(auth, db, settings, report: dict, apply: bool = False, lost_by_dms: bool = False) -> dict:
    """Copy freshly inventoried, unmapped source messages to their mapped target.

    Never run a mailbox-wide redo or change source permissions/settings. Drafts
    remain explicit findings: replaying a draft create lacks safe deduplication.
    """
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
    from itertools import islice
    from domain_guard import require_not_source
    from gmail_engine import GmailMigrator
    from verify_sample import _stop_check

    out = {"candidates": 0, "attempted": 0, "mapped": 0, "errors": []}
    for user, services in (report.get("users") or {}).items():
        ids = sorted({i["id"] for i in (services.get("gmail") or {}).get("notCopied", [])
                      if repairable_mail_item(i) and i.get("id")})
        drafts = [i for i in (services.get("gmail") or {}).get("notCopied", []) if i.get("type") == "draft"]
        if drafts:      # never replayed (no safe dedupe for a draft create), but said, not "copied 0, no errors"
            out["draftsLeft"] = out.get("draftsLeft", 0) + len(drafts)
            out.setdefault("notes", []).append(f"{user}: {len(drafts)} draft(s) not copied: a draft is left for a "
                                               "person (no safe way to avoid a second copy)")
        # Split deliberately owes these to DMS. Recovery must not silently
        # replace the chosen transport by copying the entire deferred mailbox.
        # `lost_by_dms`: the DMS has finished and these few are named lost by Message-ID
        # (mail_completion, at most MAIL_GAP_REPAIR_MAX) -- the DMS will not import them again
        # (t11, a. -> b., 14 Dec 2026: deleted on the target by a reset after the import), so
        # they are exactly what this recovery is for.
        from config import DEFERRED_TO_DMS
        if not lost_by_dms:
            ids = [mid for mid in ids if not (
                (row := db.get_audit(user, mid, "message")) and row["status"] == DEFERRED_TO_DMS)]
        if not ids:
            continue
        out["candidates"] += len(ids)
        try:
            from db import mail_account
            target = mail_account(db, user, db.resolve_identity(user))      # a split person's mail account
            if (user.rsplit("@", 1)[-1].lower() != settings.source_domain.lower()
                    or not target or target.rsplit("@", 1)[-1].lower() != settings.target_domain.lower()):
                raise ValueError("Repair identity does not match the configured source and target domains")
            require_not_source(target.rsplit("@", 1)[-1], settings.source_domain)
            if not getattr(settings, "source_read_only", False):
                raise ValueError("Missing-mail recovery requires read-only source credentials")
            if not apply or settings.dry_run:
                continue
            st = copy.copy(settings)
            st.sample_limit = None
            st.mail_only_with_links = False
            st.redo_unrewritten_links = False
            st.migrate_gmail_settings = False
            gm = GmailMigrator(auth, db, st, user, target)
            gm.recover_unmapped = True
            gm.sync_labels()
            workers = max(1, min(8, int(getattr(st, "mail_workers", 1) or 1)))
            def one(mid):
                _stop_check()
                if not db.get_target_id(user, mid, "message"):
                    prior = db.get_audit(user, mid, "message")
                    gm._migrate_one_message({"id": mid})
                    if (prior and "Split classification incomplete" in (prior["error_message"] or "")
                            and status_of(prior["error_message"]) == 404
                            and db.get_target_id(user, mid, "message")):
                        db.log_audit(user, mid, "source_link_reference", "NEEDS_ATTENTION",
                                     "Source message contained a Drive reference unreadable before recovery. "
                                     "Available mappings were rewritten; the unavailable original URL was preserved. "
                                     "Target message content can match without establishing access to that source reference.")
                return bool(db.get_target_id(user, mid, "message"))
            # Keep a bounded queue replenished as work finishes, even if
            # a single slow message is still waiting on Google.
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="mail-recovery") as pool:
                messages = iter(ids)
                pending = set()
                try:
                    while True:
                        _stop_check()
                        for mid in islice(messages, workers * 2 - len(pending)):
                            pending.add(pool.submit(one, mid))
                        if not pending:
                            break
                        finished, pending = wait(pending, timeout=0.25, return_when=FIRST_COMPLETED)
                        for future in finished:
                            mapped = future.result()
                            out["attempted"] += 1
                            out["mapped"] += int(mapped)
                finally:
                    for future in pending:
                        future.cancel()
            failed = gm.stats.get("failed", 0)
            if failed:
                out["errors"].append(f"{user}: {failed} emails could not be copied; inspect item audit records")
        except Exception as exc:
            out["errors"].append(f"{user}: {str(exc)[:300]}")
    return out


def _content_proof(db, user, source_id, target_id):
    """The receipt that proved this exact pair's content (engine write, DMS reconcile, full or light proof), as a short
    key for the attempt fingerprint; None when there is none, and the repair then reads both messages in full."""
    try:
        row = db.conn.execute(
            "SELECT verified_at, evidence FROM migration_item_receipts WHERE source_user=? AND source_id=? "
            "AND target_id=? AND service='gmail'", (user, source_id, target_id)).fetchone()
    except Exception:      # noqa: BLE001 - no receipts table (or no ledger): nothing proven, read in full
        return None
    if not row:
        return None
    try:
        evidence = json.loads(row[1] or "{}")
    except ValueError:
        return None
    if evidence.get("contentProven") is not True or (evidence.get("findings") or {}).get("errors"):
        return None
    return "receipt:" + str(row[0])


def _claim_label_attempt(db, user, source_id, fingerprint):
    """One write attempt for unchanged evidence, including across restarts."""
    from db import utc_now
    with db.write() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS finding_repair_actions (
            source_user TEXT, service TEXT, item_id TEXT, state TEXT, detail TEXT,
            checked_at TEXT, PRIMARY KEY(source_user,service,item_id))""")
        prior = conn.execute("SELECT state,detail FROM finding_repair_actions WHERE source_user=? "
                             "AND service='gmail-labels' AND item_id=?", (user, source_id)).fetchone()
        if prior:
            try:
                previous = json.loads(prior[1])
            except (TypeError, ValueError):
                return False
            if previous.get("fingerprint") == fingerprint:
                return False
        conn.execute("INSERT OR REPLACE INTO finding_repair_actions VALUES(?,?,?,?,?,?)",
                     (user, "gmail-labels", source_id, "RUNNING", json.dumps({"fingerprint":fingerprint}), utc_now()))
    return True


def repair_verified_gmail_labels(auth, db, settings, report: dict,
                                 apply: bool = False) -> dict:
    """Align labels on verified, mapped messages whose only difference is labels.

    The message body and identity were already compared. This repairs the
    narrow, reversible label association on those exact mapped messages and
    preserves target-only labels that are not owned by this migration's label
    map. SENT/DRAFT/CHAT are left to Gmail because the API does not permit
    applying or removing them like ordinary labels.
    """
    from gmail_engine import GmailMigrator, SYSTEM_LABELS
    from verify_sample import _stop_check

    out = {"candidates": 0, "inspected": 0, "changed": 0,
           "labelsAdded": 0, "labelsRemoved": 0, "errors": []}
    migrators, synced = {}, set()
    immutable = {"SENT", "DRAFT", "CHAT"}
    for source_user, services in (report.get("users") or {}).items():
        gmail = services.get("gmail") or {}
        for item in gmail.get("differences") or []:
            _stop_check()      # an operator's Stop between messages, not after the mailbox (lessons 15, 27)
            diffs = item.get("diffs") or []
            if not diffs or not all(
                    d.startswith("labels missing on the target:")
                    or d.startswith("labels added on the target:")
                    or d == "unread state differs" for d in diffs):
                continue
            source_id, target_id = item.get("source"), item.get("target")
            if not source_id or not target_id:
                continue
            out["candidates"] += 1
            if db.get_target_id(source_user, source_id, "message") != target_id:
                out["errors"].append(f"{source_user} {source_id}: verification mapping changed; skipped")
                continue
            if not apply:
                continue
            fingerprint = None
            try:
                gm = migrators.get(source_user)
                if gm is None:
                    from db import mail_account
                    target_user = mail_account(db, source_user, db.resolve_identity(source_user))
                    if not target_user:
                        raise RuntimeError("no target account mapping")
                    gm = GmailMigrator(auth, db, settings, source_user, target_user)
                    migrators[source_user] = gm
                source = gm._retry(lambda: gm.src.users().messages().get(
                    userId="me", id=source_id, format="metadata").execute(),
                    label="repair.gmail.source-labels")
                # A stored label finding may outlive a target edit. Confirm content
                # again immediately before changing its labels -- unless this exact pair already has a content proof:
                # Gmail cannot change a message's content after it is written (the verifier's receipts rest on the
                # same fact), so reading both whole messages again proves nothing new. It cost ~50 s a message on
                # mail with attachments (a. -> b., 9 Dec 2026: 270 of ~37,000 IMPORTANT labels in an hour).
                import base64
                import verify_sample as V
                from link_rewrite import rewrite_raw
                decode = lambda value: base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
                proof = _content_proof(db, source_user, source_id, target_id)
                if proof:
                    source_raw = source
                    target_raw = gm._retry(lambda: gm.tgt.users().messages().get(
                        userId="me", id=target_id, format="minimal").execute(), label="repair.gmail.target-labels")
                    expected = actual = None
                else:
                    source_raw = gm._retry(lambda: gm.src.users().messages().get(
                        userId="me", id=source_id, format="raw").execute(), label="repair.gmail.source-content")
                    target_raw = gm._retry(lambda: gm.tgt.users().messages().get(
                        userId="me", id=target_id, format="raw").execute(), label="repair.gmail.target-content")
                    expected = source_raw.get("raw")
                    actual = target_raw.get("raw")
                    if not isinstance(expected, str) or not isinstance(actual, str):
                        raise RuntimeError("Fresh message content unavailable; label repair held")
                    if getattr(settings, "rewrite_drive_links", False):
                        # rewrite_raw takes the base64 text, not bytes (passed bytes it did nothing, so every message whose
                        # links were rewritten was held), and the copy the target names counts when it is one of the file's
                        # genuine copies (one source file shared with many users has a copy per user): the verifier's rule
                        expected = rewrite_raw(expected, V.copy_lookup(db, V.mail_text(decode(actual))))[0]
                    expected = decode(expected)
                    if V.compare_message(expected, decode(actual))[0] == "different":
                        raise RuntimeError("Fresh message content differs; label repair held")
                if db.get_target_id(source_user, source_id, "message") != target_id:
                    raise RuntimeError("Verification mapping changed during inspection; label repair held")
                if source_user not in synced:      # once per user: two label lists a message was most of its cost
                    gm.sync_labels()
                    synced.add(source_user)
                desired = set(gm._map_label_ids(source_raw.get("labelIds") or []))
                current = set(target_raw.get("labelIds") or [])
                source = source_raw
                user_labels = set(db.get_label_map(source_user).values())
                # Primary (CATEGORY_PERSONAL) is the verifier's "no category" (_primary_is_no_category): Gmail puts it
                # back the moment it is removed, so removing it and then checking for it never converged (a. -> b.,
                # 8 Dec 2026: 3,749 repairs in 211 users read ERROR, still extra=['CATEGORY_PERSONAL']).
                manageable = (user_labels | (desired | current) & SYSTEM_LABELS) - immutable - {"CATEGORY_PERSONAL"}
                add = sorted((desired - current) & manageable)
                remove = sorted((current - desired) & manageable)
                out["inspected"] += 1
                if not add and not remove:
                    continue
                if settings.dry_run:
                    continue
                import hashlib
                def content_key(raw):
                    headers, body = V.normalise_message(raw)
                    return hashlib.sha256(json.dumps(headers, sort_keys=True).encode() + b"\0" + body).hexdigest()
                fingerprint = hashlib.sha256(json.dumps({"rule":2, "target":target_id,
                    "desired":sorted(desired), "current":sorted(current),
                    "expected":proof if proof else content_key(expected),
                    "actual":proof if proof else content_key(decode(actual))}, sort_keys=True).encode()).hexdigest()
                if not _claim_label_attempt(db, source_user, source_id, fingerprint):
                    fingerprint = None
                    raise RuntimeError("Unchanged label repair already attempted; investigation required before another write")
                gm.limiter.acquire()
                gm._retry(lambda ids=[target_id], a=add, r=remove:
                          gm.tgt.users().messages().batchModify(
                              userId="me", body={"ids": ids,
                                                "addLabelIds": a,
                                                "removeLabelIds": r}).execute(),
                          label="repair.gmail.message-labels")
                after = gm._retry(lambda: gm.tgt.users().messages().get(
                    userId="me", id=target_id, format="metadata").execute(), label="repair.gmail.labels-readback")
                fresh_source = gm._retry(lambda: gm.src.users().messages().get(
                    userId="me", id=source_id, format="metadata").execute(), label="repair.gmail.source-labels-readback")
                if (set(after.get("labelIds") or []) & manageable) != (desired & manageable):
                    raise RuntimeError("Target labels did not match after repair; still missing=" +
                                       repr(sorted((desired - set(after.get("labelIds") or [])) & manageable)) +
                                       "; still extra=" + repr(sorted((set(after.get("labelIds") or []) - desired) & manageable)))
                if set(fresh_source.get("labelIds") or []) != set(source.get("labelIds") or []):
                    raise RuntimeError("Source labels changed during repair; a fresh check is required")
                from finding_repairs import record
                record(db, source_user, "gmail-labels", source_id, "VERIFIED", {"target": target_id,
                    "scope": "labels only; content freshly compared before this attempt", "fingerprint": fingerprint})
                out["changed"] += 1
                out["labelsAdded"] += len(add)
                out["labelsRemoved"] += len(remove)
            except Exception as exc:      # noqa: BLE001 - keep repairing other mapped messages
                if fingerprint:
                    from finding_repairs import record
                    record(db, source_user, "gmail-labels", source_id, "ERROR", {
                        "fingerprint": fingerprint, "target": target_id, "reason": str(exc)[:160]})
                out["errors"].append(f"{source_user} {source_id}: {str(exc)[:160]}")
    return out


def repair_verified_native_links(auth, db, settings, report: dict, apply: bool = False) -> dict:
    """Rewrite known migrated IDs inside exact mapped native TARGET documents.

    Only a link-only verification finding is eligible. Content discrepancies,
    ambiguous duplicates and missing files are not an invitation to overwrite a
    document. Recheck the mapping, type and ownership role immediately before use.
    """
    from drive_engine import _NATIVE_KIND, _native_project_limiter
    import account_in_use
    import link_rewrite
    import shared_drives
    from resilience import retry_on_google_error
    out = {"candidates": 0, "inspected": 0, "changed": 0, "requests": 0, "errors": []}
    call = lambda fn, **_: retry_on_google_error(max_retries=settings.max_retries)(fn)()      # noqa: E731
    for user, services in (report.get("users") or {}).items():
        inside = None
        for item in (services.get("drive") or {}).get("differences") or []:
            diffs = item.get("diffs") or []
            if not diffs or not all(d.startswith(link_rewrite.OLD_LINKS_INSIDE) for d in diffs):
                continue
            sid, tid = item.get("source"), item.get("target")
            if not sid or not tid or sid == tid:
                continue
            out["candidates"] += 1
            if db.get_target_id(user, sid, "file") != tid:
                out["errors"].append(f"{user} {sid}: verification mapping changed; skipped")
                continue
            if not apply or settings.dry_run:
                continue
            try:
                target_user = db.resolve_identity(user)
                if not target_user:
                    raise RuntimeError("no target account mapping")
                import domain_guard
                domain_guard.require_not_source(target_user.rsplit("@", 1)[-1],
                    getattr(settings, "source_domain", user.rsplit("@", 1)[-1]))
                inside = inside or shared_drives.Inside(auth, db, settings, user, target_user)
                at = inside(sid)
                source = at.source_drive(user).files().get(fileId=sid, fields="id,mimeType", supportsAllDrives=True).execute()
                target = at.target_drive(target_user).files().get(fileId=tid, fields="id,mimeType,trashed", supportsAllDrives=True).execute()
                kind = _NATIVE_KIND.get(source.get("mimeType"))
                if not kind or target.get("trashed") or source.get("mimeType") != target.get("mimeType"):
                    raise RuntimeError("native type changed or target is unavailable")
                out["inspected"] += 1
                svc, used = at.target_drive(target_user), account_in_use.keeps(settings)
                theirs = used and account_in_use.copy_edited(db, svc, call, user, sid, tid, by_time=True)
                count = link_rewrite.rewrite_native(kind, at.api("target", kind, target_user), tid,
                    db.target_for_source_id, pace=lambda op: _native_project_limiter(kind, op).acquire(), apply=True)
                if count and used:      # elsewhere fix_modified_times puts the time back
                    if not theirs:      # or this write would read as an edit of the person's
                        account_in_use.content_written(db, user, sid)
                    when = theirs or db.last_synced_modified_time(user, sid, "file")
                    if when:
                        call(lambda: svc.files().update(fileId=tid, body={"modifiedTime": when}, supportsAllDrives=True,
                                                        fields="id").execute())
                out["changed"] += int(count > 0)
                out["requests"] += count
            except Exception as exc:
                out["errors"].append(f"{user} {sid}: {str(exc)[:160]}")
    return out


def triage(db) -> dict:
    """The survey split into what a retry could fix and what it could not.

    A failures page listing 32 rows of equal weight is how the one that
    matters hides behind thirty-one that cannot move. On this tenant that is
    literally the shape: 29 organizer-role grants that can never succeed, and
    a single 503 from Google's auth backend that a retry clears.
    """
    s = survey(db)
    counts = {k: v for k, v in s.items()
              if k not in ("total", "false_done", "user_stale")}
    retryable = sum(v for k, v in counts.items() if k in RETRYABLE_FAMILIES)
    permanent = sum(v for k, v in counts.items() if k not in RETRYABLE_FAMILIES)
    return {
        "total": s["total"],
        "retryable": retryable,
        "permanent": permanent,
        # Named rather than folded into "other": an unclassified failure is a
        # family nobody has looked at yet, which is a different thing from a
        # known-permanent one and must not be counted as either.
        "unclassified": max(0, s["total"] - retryable - permanent),
        "families": {k: v for k, v in counts.items() if v},
    }


def stale_grantee_failures(db, directory=None) -> list:
    """ACL failures blaming a grantee that has an account now.

    Verified against the directory when one is given, because "the mailbox
    exists today" is the entire claim being made. Without it the rows are
    left alone: guessing that a failure is obsolete is how a real one gets
    hidden.
    """
    rows = db.conn.execute(
        "SELECT source_user, item_id, timestamp FROM audit_log "
        "WHERE status='FAILED' AND item_type='acl' AND error_message LIKE ?",
        (f"%{NO_ACCOUNT}%",)).fetchall()
    if directory is None:
        return []
    # The grantee is the half after the colon in the audit key.
    seen: dict = {}
    out = []
    for r in rows:
        grantee = r["item_id"].split(":", 1)[1] if ":" in r["item_id"] else ""
        if not grantee:
            continue
        if grantee not in seen:
            try:
                directory.users().get(userKey=grantee,
                                      fields="primaryEmail").execute()
                seen[grantee] = True
            except Exception:      # noqa: BLE001
                # ONLY a successful lookup counts as "this account exists".
                #
                # The first version treated anything that was not a 404 as
                # confirmation, which turned a 403 -- an address this admin
                # may not query -- into "the account is back", and would have
                # marked a real, current failure resolved on the strength of
                # a permission error. Live, the directory pass emitted a 403.
                # Not knowing and knowing-it-exists must not lead to the same
                # place.
                seen[grantee] = False
        if seen[grantee]:
            out.append(r)
    return out


def reapply_owed_grants(auth, db, settings, apply: bool = False) -> dict:
    """Grant the shares that were owed to a colleague with no target account, now
    that the account exists.

    A run for a few users shares their files with colleagues who are not on the
    target yet (live: fiona's and seeduser160's files, shared with 67 colleagues
    Delete users had removed). Nothing put those back when the colleagues were
    migrated later. Each one is granted through the engine's own _sync_acls, limited
    to the owed keys, so the role, expiry and inheritance are translated exactly as
    the migration translates them. Older runs recorded these as
    SKIPPED_GRANTEE_NOT_ON_GOOGLE; a colleague's are taken too. Only a successful
    directory lookup counts as "the account exists". Never raises.
    """
    from config import OWED_GRANT
    from drive_engine import DriveMigrator, _in_target_domain
    from resilience import DailyQuotaGuard

    out = {"owed": 0, "ready": 0, "granted": 0, "errors": []}
    by_user: dict[str, dict[str, set[str]]] = {}
    for r in db.conn.execute(
            "SELECT source_user, item_id FROM audit_log WHERE item_type='acl' AND status IN (?,?)",
            (OWED_GRANT, "SKIPPED_GRANTEE_NOT_ON_GOOGLE")):
        sid, _, grantee = r["item_id"].partition(":")
        if "@" not in grantee or not _in_target_domain(grantee, settings):
            continue                       # an outsider: no directory to ask
        out["owed"] += 1
        by_user.setdefault(r["source_user"], {}).setdefault(sid, set()).add(r["item_id"])
    delegates = db.conn.execute(
        "SELECT source_user, item_id FROM audit_log WHERE item_type='delegate' AND status=?",
        (OWED_GRANT,)).fetchall()
    out["owed"] += len(delegates)
    if not by_user and not delegates:
        return out
    try:
        directory = auth.directory("target")
    except Exception as exc:      # noqa: BLE001
        out["errors"].append(f"directory: {str(exc)[:160]}")
        return out
    exists: dict[str, bool] = {}

    def has_account(email: str) -> bool:
        if email not in exists:
            try:
                directory.users().get(userKey=email, fields="primaryEmail").execute()
                exists[email] = True
            except Exception:      # noqa: BLE001 - not found, or could not ask
                exists[email] = False
        return exists[email]

    migrators: dict[str, DriveMigrator] = {}
    attempted: list[tuple[str, str, str, set[str]]] = []
    for user, files in by_user.items():
        for sid, keys in files.items():
            ready = {k for k in keys if has_account(k.partition(":")[2])}
            out["ready"] += len(ready)
            target_id = db.target_for_source_id(sid) if ready else None
            if not apply or not target_id:
                continue
            try:
                if user not in migrators:
                    target_user = db.resolve_identity(user) or user
                    migrators[user] = DriveMigrator(auth, db, settings, user, target_user,
                                                    DailyQuotaGuard(db, target_user,
                                                                    settings.effective_upload_cap()))
                out["granted"] += migrators[user].reapply_acls(sid, target_id, only=ready)
                attempted.append((user, sid, target_id, ready))
            except Exception as exc:      # noqa: BLE001
                out["errors"].append(f"{user} {sid}: {str(exc)[:160]}")
    # Second pass, after every folder above has had its grants: a share the file
    # inherits from its folder is never granted on the file itself (the engine leaves
    # it to the folder), so its row stayed "owed" forever. Live: 27,633 such rows
    # after a repair granted the folders -- 30 of 30 sampled already had access.
    out["covered"] = 0
    for user, sid, target_id, ready in attempted:
        still = [k for k in ready
                 if (lambda row: row is not None and row["status"] == OWED_GRANT)(
                     db.get_audit(user, k, "acl"))]
        if not still:
            continue
        try:
            dm = migrators[user]
            perms = every_permission(lambda p, t=target_id: dm._retry(lambda: dm.tgt.permissions().list(
                fileId=t, supportsAllDrives=True, pageToken=p,
                fields="nextPageToken,permissions(emailAddress,view)").execute()))
        except Exception as exc:      # noqa: BLE001
            out["errors"].append(f"{user} {sid}: {str(exc)[:160]}")
            continue
        have = {(x.get("emailAddress") or "").lower() for x in perms}
        for k in still:
            if k.partition(":")[2].lower() in have:
                db.log_audit(user, k, "acl", "SUCCESS",
                             "has access on the target -- inherited from its folder")
                out["covered"] += 1
    # A mail delegate owed the same way: item_id is the delegate's target address.
    for r in delegates:
        if not has_account(r["item_id"]):
            continue
        out["ready"] += 1
        if not apply:
            continue
        try:
            owner = db.resolve_identity(r["source_user"]) or r["source_user"]
            auth.target_gmail(owner).users().settings().delegates().create(
                userId="me", body={"delegateEmail": r["item_id"]}).execute()
            db.log_audit(r["source_user"], r["item_id"], "delegate", "SUCCESS")
            out["granted"] += 1
        except Exception as exc:      # noqa: BLE001 - stays owed for the next repair
            out["errors"].append(f"{r['source_user']} delegate {r['item_id']}: {str(exc)[:160]}")
    return out


def forms_to_rebuild_users(db, settings) -> list[str]:
    """Users with a Form left for a person -- recorded before the Forms API rebuild
    existed, or while its pass was off -- now that a Drive re-walk can rebuild it
    (native_api.copy_form). Live, dharan.gov.np: 9 Forms whose owners had finished their
    Drive pass, so a resumed run never revisited them."""
    if not getattr(settings, "migrate_forms", False):
        return []
    return [r[0] for r in db.conn.execute(
        "SELECT DISTINCT source_user FROM audit_log WHERE status='SKIPPED_UNEXPORTABLE' "
        "AND item_type='file' AND error_message LIKE '%application/vnd.google-apps.form%'")]


def stranded_drive_users(db) -> list[str]:
    """Source users with a file/folder/shortcut that permanently failed its copy,
    scoped to the current corpus and excluding the two families that already have
    their own repair path (scope-403 and the transient backend error) -- same
    exclusion as the `drive_stragglers` count in survey(), so the two never disagree
    about how many there are.
    """
    marks = ",".join("?" for _ in DRIVE_STRAGGLER_TYPES)
    rows = db.conn.execute(
        f"""SELECT DISTINCT source_user FROM audit_log a
             WHERE status='FAILED' AND item_type IN ({marks})
               AND error_message NOT LIKE ? AND error_message NOT LIKE ?
               AND EXISTS (SELECT 1 FROM identity_map m
                            WHERE m.source_email = a.source_user)""",
        (*DRIVE_STRAGGLER_TYPES, f"%{SCOPE_403}%", f"%{BACKEND_5XX}%")).fetchall()
    return [r["source_user"] for r in rows]


def unresolved_shortcut_users(db) -> list[str]:
    """Source users with a shortcut skipped because what it points at had no copy yet
    (SKIPPED_UNRESOLVED_TARGET), still unmapped, where some Drive copy has been made
    since -- so a re-walk may now resolve it (the engine also looks at other users'
    copies now). Never the same user forever: nothing new copied, nothing re-walked."""
    return [r["source_user"] for r in db.conn.execute(
        """SELECT DISTINCT a.source_user FROM audit_log a
            WHERE a.item_type='shortcut' AND a.status='SKIPPED_UNRESOLVED_TARGET'
              AND NOT EXISTS (SELECT 1 FROM id_mapping m WHERE m.source_user=a.source_user
                              AND m.source_id=a.item_id AND m.type='shortcut')
              AND EXISTS (SELECT 1 FROM identity_map i WHERE i.source_email=a.source_user)
              AND EXISTS (SELECT 1 FROM id_mapping n WHERE n.type IN ('file','folder')
                          AND n.created_at > a.timestamp)""")]


NOT_FOUND = "File not found"
FORBIDDEN_BARE = "'reason': 'forbidden'"     # Google's unnamed 403, as resilience leaves it in the text


def _cannot_open(migrator, sid: str) -> bool:
    """The old account answers 404 for the file itself: deleted, or no longer shared with them."""
    try:
        migrator._retry(lambda: migrator.src.files().get(fileId=sid, fields="id", supportsAllDrives=True).execute(),
                        write=False, tenant="source")
        return False
    except Exception as exc:      # noqa: BLE001
        return status_of(exc) == 404


def retry_unreadable_reads(auth, db, settings, apply: bool = False) -> dict:
    """Retry the share list and comments of copied files whose source read answered 404.

    Live, dharan -> s.: older link-shared files need their resource key on every read
    (resource_keys.py); without it the file itself, its permissions and its comments read
    "File not found". A re-walk retries an uncopied file, but skips one already copied --
    so its share list and comments would stay failed for good. Runs after the re-walk,
    whose listings have put the keys in the ledger."""
    rows = db.conn.execute(
        "SELECT a.source_user, a.item_id, a.item_type, a.error_message FROM audit_log a WHERE a.status='FAILED' "
        "AND a.item_type IN ('acl','comment') "
        "AND a.id=(SELECT MAX(id) FROM audit_log b WHERE b.source_user=a.source_user "
        "AND b.item_id=a.item_id AND b.item_type=a.item_type) "
        "AND (a.item_type='comment' OR a.item_id LIKE '%:(list-failed)')").fetchall()
    # A network drop too (P3.7 run 14: three c10 comments failed in a two-minute DNS drop and stayed failed), and a
    # write whose reply was lost: a re-run of the pass skips the mapped file, so its comment stayed FAILED through
    # pass_retry's two rounds (err:run.reply_lost, VM, 29 Nov 2026). _sync_comments reconciles the earlier attempt
    # (comment_delivery_attempts) before it writes, so the comment that landed is adopted, never posted twice.
    import known_issues
    import resilience
    # And Google's bare 403 "Forbidden" (reason 'forbidden', not a named permission refusal): t20's comment lists answered
    # it 44 times on 2 Dec 2026 (a. -> b.) and read fine on 7 Dec, while the failures held t20's mail for days.
    # _sync_comments reconciles before it writes, so a retry never posts a comment twice.
    # And what came while somebody's old account had no Drive for a while (lesson 316): asked about once it has one again.
    off = not_there(db.conn)
    rows = [r[:3] for r in rows if NOT_FOUND in (r[3] or "") or FORBIDDEN_BARE in (r[3] or "")
            or resilience.network_down(RuntimeError(r[3] or ""))
            or known_issues.classify_failure(r[2], r[3] or "") in ("run.reply_lost", "run.service_off") and (r[0], "drive") not in off]
    out = {"candidates": len(rows), "fixed": 0, "errors": []}
    if not apply or not rows:
        return out
    from drive_engine import DriveMigrator, DailyQuotaGuard
    migrators: dict[str, DriveMigrator] = {}
    for user, item_id, kind in rows:
        sid = item_id.split(":(list-failed)")[0]
        tid = db.target_for_source_id(sid)
        if not tid:
            continue                       # not copied yet: the re-walk's job
        try:
            if user not in migrators:
                tgt = db.resolve_identity(user) or user
                migrators[user] = DriveMigrator(auth, db, settings, user, tgt,
                                                DailyQuotaGuard(db, tgt, settings.effective_upload_cap()))
            m = migrators[user]
            if kind == "acl":
                m.reapply_acls(sid, tid)
            else:
                item = {"id": sid, "modifiedTime": db.last_synced_modified_time(user, sid, "file")}
                m._their_edit(item, tid)
                n = m._sync_comments(sid, tid, standing=True)
                m._restore_modified_time(tid, item, n, late_bump=True)
            # A read that works closes its own row. One still failed has failed again: it was called "read again by
            # repair" all the same, and its comments or shares were missing without a word (lesson 231).
            again = db.get_audit(user, item_id, kind)
            if again and again["status"] == "FAILED":
                if NOT_FOUND in (again["error_message"] or "") and _cannot_open(m, sid):
                    db.log_audit(user, item_id, kind, "SOURCE_GONE", "the old account can no longer open this file")
                else:
                    out["errors"].append(f"{user} {sid} {kind}: {(again['error_message'] or '')[:160]}")
                    continue
            out["fixed"] += 1
        except Exception as exc:      # noqa: BLE001 - one item never stops the rest
            out["errors"].append(f"{user} {sid} {kind}: {str(exc)[:160]}")
    for m in migrators.values():      # a comment re-stamps its file minutes later: the same late check the Drive pass runs
        m._verify_modified_times()
    return out


def recheck_reset_leftovers(auth, db, settings, apply: bool = False) -> dict:
    """Compare again every message held as "Existing destination Message-ID has different content" (a person's call,
    so no retry touches it) and adopt the target copy when the comparison now reads it identical or equivalent.

    dharan, 26-27 Nov 2026: 923 such messages on 14 users were Bitport's own October copies -- the source message
    byte for byte plus the trace headers Gmail adds on insert (Delivered-To, Received, X-Received) -- that a stricter
    comparison of the day refused. Read-only on both mailboxes: the only writes are the ledger's mapping and status.
    A copy in Trash, more than one copy, or a real difference stays for a person."""
    import base64
    import email

    from config import GMAIL_RECOVERY_DIFFERENT
    from verify_sample import compare_message
    rows = db.conn.execute("SELECT source_user, item_id FROM audit_log WHERE item_type='message' AND status='FAILED' "
                           "AND error_message LIKE ?", (GMAIL_RECOVERY_DIFFERENT + "%",)).fetchall()
    out = {"candidates": len(rows), "adopted": 0, "left": 0, "errors": []}
    if not apply or not rows:
        return out
    decode = lambda r: base64.urlsafe_b64decode(r + "=" * (-len(r) % 4))      # noqa: E731
    for user, sid in rows:
        try:
            from db import mail_account
            target = mail_account(db, user, db.resolve_identity(user))      # a split person's mail account
            raw = decode(auth.source_gmail(user).users().messages().get(userId="me", id=sid, format="raw").execute()["raw"])
            mid = (email.message_from_bytes(raw).get("Message-ID") or "").strip().strip("<>")
            tgt = auth.target_gmail(target)
            hits = tgt.users().messages().list(userId="me", q=f"rfc822msgid:{mid}", includeSpamTrash=True,
                                               maxResults=3).execute().get("messages", []) if mid and target else []
            if len(hits) != 1:
                out["left"] += 1
                continue
            got = tgt.users().messages().get(userId="me", id=hits[0]["id"], format="raw").execute()
            verdict, _ = compare_message(raw, decode(got.get("raw", "")))
            if "TRASH" in (got.get("labelIds") or []) or verdict not in ("identical", "equivalent"):
                out["left"] += 1
                continue
            db.record_mapping(user, sid, hits[0]["id"], "message")
            db.log_audit(user, sid, "message", "SUCCESS", f"compared again: the target copy is the same message ({verdict})")
            out["adopted"] += 1
        except Exception as exc:      # noqa: BLE001 - one message never stops the rest
            out["errors"].append(f"{user} {sid}: {str(exc)[:160]}")
    return out


def unmapped_source_users(db) -> list[str]:
    """Source users the one-to-one check found a source Drive file with no copy for, still
    open. Not a failure row: the walk never saw it (live, dharan: files personal accounts
    put into the users' own folders -- drive_engine._sync_outsiders_here now copies them),
    so only a re-walk can. A fresh complete check resolves the finding and ends the re-walks."""
    if not db.conn.execute("SELECT 1 FROM sqlite_master WHERE name='verification_repair_queue'").fetchone():
        return []
    return [r[0] for r in db.conn.execute(
        """SELECT DISTINCT q.source_user FROM verification_repair_queue q
            WHERE q.service='drive' AND q.state NOT IN ('RESOLVED','OUT_OF_SCOPE') AND q.detail LIKE '%UNMAPPED_SOURCE%'
              AND EXISTS (SELECT 1 FROM identity_map i WHERE i.source_email=q.source_user)""")]


def misread_shared_drive_users(db) -> list[str]:
    """Source users holding a SKIPPED_OTHER_ORG_SHARED_DRIVE written before 2026-10-24: a
    malformed field selection made Google refuse every listing of a folder shared in from
    outside, and the refusal was read as "another organisation's shared drive" (dharan:
    2,983 items, 32 users, in personal accounts' ordinary folders). A real one now names its
    drive -- "(drive <id>)" -- so a re-walk replaces each old row, copied or re-recorded, and
    the user drops out of this list."""
    return [r[0] for r in db.conn.execute(
        """SELECT DISTINCT a.source_user FROM audit_log a
            WHERE a.status='SKIPPED_OTHER_ORG_SHARED_DRIVE' AND a.error_message NOT LIKE '%(drive %'
              AND a.id=(SELECT MAX(id) FROM audit_log b WHERE b.source_user=a.source_user
                        AND b.item_id=a.item_id AND b.item_type=a.item_type)
              AND NOT EXISTS (SELECT 1 FROM id_mapping m WHERE m.source_user=a.source_user AND m.source_id=a.item_id)
              AND EXISTS (SELECT 1 FROM identity_map i WHERE i.source_email=a.source_user)""")]


def pending_share_users(db) -> list[str]:
    """Source users with a copied item whose sharing or link rewrite was started and
    never finished (an `acl_pass`/`links_pass` PENDING mark, or a FAILED native
    `link_rewrite`), still in the corpus. Only a Drive walk over the file finishes it."""
    return [r["source_user"] for r in db.conn.execute(
        """SELECT DISTINCT source_user FROM audit_log a
            WHERE ((item_type IN ('acl_pass','links_pass') AND status='PENDING')
                   OR (item_type='link_rewrite' AND status LIKE 'FAILED%'))
              AND EXISTS (SELECT 1 FROM identity_map m WHERE m.source_email = a.source_user)""")]


def relink_pending_mail(auth, db, settings, apply: bool = False) -> dict:
    """Repoint mail written while a Drive file it links had no copy yet (`link_pending` rows, written by the
    Gmail engine), now that at least one of those files has one: the engine's own redo -- the old target copy
    trashed, the rewritten one inserted and checked. A link to a file that never maps (outside both tenants)
    leaves its row alone. The row names what is still left of its links, so an email whose files come one by one
    (everybody signs in on a day of their own, lesson 317) is replaced once for each."""
    import copy
    from concurrent.futures import ThreadPoolExecutor
    from gmail_engine import GmailMigrator
    from resilience import shutdown_requested
    out = {"pending": 0, "relinked": 0, "errors": []}
    rows = db.conn.execute(
        "SELECT source_user, item_id, error_message FROM audit_log WHERE item_type='link_pending' AND status='LINK_PENDING' "
        "AND source_user IN (SELECT source_email FROM identity_map WHERE entity_type='user')"      # who is left out waits
    ).fetchall()
    due: dict = {}
    off = not_there(db.conn)
    for user, mid, ids in rows:
        out["pending"] += 1
        if (user, "gmail") in off:      # no mailbox there to read it from: it waits too
            continue
        try:
            if any(db.target_for_source_id(i) for i in json.loads(ids or "[]")):
                due.setdefault(user, []).append(mid)
        except ValueError:
            continue
    if not due or not apply or settings.dry_run:
        out["due"] = sum(map(len, due.values()))
        return out
    st = copy.copy(settings)
    st.redo_unrewritten_links = True
    st.rewrite_drive_links = True
    st.mail_only_with_links = False
    st.migrate_gmail_settings = False
    for user, mids in due.items():
        try:
            from db import mail_account
            target = mail_account(db, user, db.resolve_identity(user))      # a split person's mail account
            if not target:
                raise ValueError("no target account mapped")
            gm = GmailMigrator(auth, db, st, user, target)
            gm.sync_labels()
            gm.due_again = True      # replaced once already or not: the record says that a link is left
            with ThreadPoolExecutor(max(1, int(getattr(st, "mail_workers", 1) or 1))) as pool:
                list(pool.map(lambda mid: shutdown_requested() or gm._migrate_one_message({"id": mid}), mids))
            out["relinked"] += gm.stats["inserted"]
        except Exception as exc:      # noqa: BLE001 - one user's failure does not stop the others
            out["errors"].append(f"relink mail {user}: {str(exc)[:160]}")
    return out


def retry_drive_stragglers(auth, db, settings, apply: bool = False,
                          users: list[str] | None = None, _migrate_user=None) -> dict:
    """Re-run just Drive for users with a stranded file/folder/shortcut.

    Unlike Gmail and Calendar (retry_failed.py's whole reason for existing), Drive
    lists every file on every run and skips anything already mapped -- drive_engine's
    own get_target_id check, at the top of both the folder and file branches of the
    walk. So a plain re-run of Drive for just the affected users retries exactly what
    is still missing, at the cost of walking their tree again to find it; no bespoke
    per-item re-fetch needed, unlike the message/event case.

    Deliberately reuses main.migrate_user (services={'drive'}) rather than
    constructing DriveMigrator directly, so this reads and writes the SAME
    identity_map status the ordered pass loop itself depends on. That is only
    correct because every caller here runs it at a PASS BOUNDARY (see
    main._repair_between_passes and run_all below) -- after the previous pass's
    own worker pool has fully drained and before the next one starts, never
    concurrently with another pass touching the same user.
    """
    from main import migrate_user as _default_migrate_user
    migrate_user = _migrate_user or _default_migrate_user
    targets = dict(db.conn.execute(
        "SELECT source_email, target_email FROM identity_map").fetchall())
    stats = {"attempted": 0, "retried": 0, "unmapped_users": 0, "errors": []}
    if users is None:
        users = list(dict.fromkeys(stranded_drive_users(db) + pending_share_users(db)
                                   + forms_to_rebuild_users(db, settings)
                                   + unresolved_shortcut_users(db)
                                   + unmapped_source_users(db)
                                   + misread_shared_drive_users(db)))
    for src in users:
        tgt = targets.get(src)
        if not tgt:
            # No target account: nothing for a re-walk to write into.
            stats["unmapped_users"] += 1
            continue
        stats["attempted"] += 1
        if not apply:
            continue
        st = settings
        if settings is not None:
            # A re-walk for stragglers, not a migration: the full first-pass acceptance
            # check (every file's content, again) and the on-finish checks belong to the
            # One-to-one run that follows. Live (dharan, 2026-10-23): ward14's re-walk
            # took a minute and its acceptance check then held the repair for hours.
            st = copy.copy(settings)
            st.first_pass_acceptance = False
            st.verify_on_complete = False
            st.tally_on_complete = False
        if settings is not None and settings.transfer_mode != "move" and db.conn.execute(
                "SELECT 1 FROM id_mapping WHERE source_user=? AND type='file' "
                "AND source_id = target_id LIMIT 1", (src,)).fetchone():
            # Its files were MOVED: what is left goes the same way, never copied instead
            # (the end-of-run repair runs in the API's own mode, a copy).
            st = copy.copy(st)
            st.transfer_mode = "move"
        try:
            result = migrate_user(auth, db, st, src, tgt, {"drive"},
                                  delta=False, delta_days=0)
            if result.get("status") not in ("FAILED", "BLOCKED"):
                stats["retried"] += 1
            else:
                why = "; ".join(f"{k}: {str(v)[:160]}" for k, v in (result.get("failed_services") or {}).items())
                stats["errors"].append(f"{src} drive re-walk {result.get('status')}: {why or 'see the user note'}")
        except Exception as exc:      # noqa: BLE001 - report, never abort the caller
            stats["errors"].append(f"{src} drive: {str(exc)[:120]}")
    return stats


def broken_folder_grants(db, since: str | None = None) -> dict:
    """Folder shares that failed, and how many files sit behind them.

    Once inherited grants are folder-derived, a folder's share is the ONLY
    thing granting access to everything inside it. A failed folder grant
    therefore takes every file in that folder with it -- where the old
    per-file recreation would have left each file holding its own copy.

    That makes a failed folder grant categorically more serious than a
    failed file grant, and the raw failure count says nothing about the
    difference: live, 265 folder-grant failures across 147 folders sat in
    the same total as 142 file-grant failures, while accounting for 1,050
    inaccessible files against those files' own 142.

    Blast radius is counted from direct children only. A folder tree could
    be walked transitively, but parent_target_id gives the direct answer
    cheaply and understates rather than overstates -- which is the right
    direction for a number that decides how alarmed to be.

    `since` scopes this to failures the CURRENT run produced, and matters
    more than it looks. audit_log survives a wipe on purpose, so old FAILED
    rows persist; as a re-run re-creates folders, those stale rows start
    finding a matching mapping and the count climbs on its own. Live it went
    1 -> 9 -> 98 with a "952 files at risk" warning attached, and every
    folder sampled turned out to HOLD the grant it was reported as missing.
    They are satisfied by inheritance from a parent, so nothing wrote an
    explicit SUCCESS row to overwrite the old failure.

    Without `since` this still reports everything, which is what a
    post-run repair wants; the live dashboard passes the run start so it
    warns about what this run actually broke.
    """
    where = ""
    params: list = []
    if since:
        where = " AND a.timestamp >= ?"
        params = [since]
    folders = [r["src"] for r in db.conn.execute(
        f"""SELECT DISTINCT substr(a.item_id, 1, instr(a.item_id, ':') - 1) AS src
             FROM audit_log a
            WHERE a.item_type = 'acl' AND a.status = 'FAILED'
              AND instr(a.item_id, ':') > 0{where}
              AND EXISTS (SELECT 1 FROM id_mapping m
                           WHERE m.source_user = a.source_user
                             AND m.source_id = substr(a.item_id, 1,
                                                      instr(a.item_id, ':') - 1)
                             AND m.type = 'folder')""", params) if r["src"]]
    out = {"folders": len(folders), "grants": 0, "files_behind": 0}
    if not folders:
        return out
    marks = ",".join("?" * len(folders))
    out["grants"] = db.conn.execute(
        f"""SELECT COUNT(*) c FROM audit_log
             WHERE item_type='acl' AND status='FAILED'
               AND substr(item_id, 1, instr(item_id, ':') - 1) IN ({marks})""",
        folders).fetchone()["c"]
    targets = [r["target_id"] for r in db.conn.execute(
        f"SELECT target_id FROM id_mapping WHERE type='folder' "
        f"AND source_id IN ({marks})", folders)]
    if targets:
        m2 = ",".join("?" * len(targets))
        out["files_behind"] = db.conn.execute(
            f"SELECT COUNT(*) c FROM id_mapping WHERE type='file' "
            f"AND parent_target_id IN ({m2})", targets).fetchone()["c"]
    return out


def false_done_users(db) -> list:
    """Users marked DONE that migrated nothing and recorded failures.

    "Done" has to mean the work happened. Live, seeduser382 finished with
    zero id_mapping rows, zero SUCCESS rows and one HTTP 401 -- and the
    report read "201 done, 0 users failed". A user whose every attempt
    failed was being counted as a success, in the one number an operator
    trusts to decide a migration is finished.

    Both conditions are required. A genuinely empty mailbox migrates nothing
    and that is a correct DONE; what makes this wrong is nothing migrated
    AND something failed.
    """
    return db.conn.execute(
        """SELECT i.source_email, i.target_email FROM identity_map i
            WHERE i.status = 'DONE'
              AND NOT EXISTS (SELECT 1 FROM id_mapping m
                               WHERE m.source_user = i.source_email)
              AND EXISTS (SELECT 1 FROM audit_log a
                           WHERE a.source_user = i.source_email
                             AND a.status = 'FAILED')""").fetchall()


def demote_false_done(db, rows, dry_run: bool = True) -> int:
    """Put them back to FAILED, carrying the reason that actually stopped them.

    Not reopened to PENDING: that would hide the problem behind a retry that
    is very likely to fail the same way, and the operator would learn nothing
    until the next run finished. FAILED with the real error is the honest
    state, and re-running is still available afterwards.
    """
    if dry_run:
        return len(rows)
    n = 0
    for r in rows:
        why = db.conn.execute(
            "SELECT error_message FROM audit_log WHERE source_user=? "
            "AND status='FAILED' ORDER BY timestamp DESC LIMIT 1",
            (r["source_email"],)).fetchone()
        db.set_identity_status(
            r["source_email"], "FAILED",
            "marked done but migrated nothing and recorded failures: "
            + ((why["error_message"] if why else "") or "")[:400])
        n += 1
    return n


def stale_user_failures(db) -> list:
    """User-level failures for users that subsequently migrated.

    A per-user failure is recorded when the whole user could not be started
    -- almost always because impersonation failed. Live, 175 of those read
    "invalid_grant: Invalid email or User ID", every one written while that
    target account was deleted. The user migrated fine on a later pass and
    is DONE now, but the row stayed and kept the user in the report's
    did-not-migrate list.

    identity_map.status is the authority on whether a user migrated -- it is
    what the engine itself writes when the user finishes -- so no network
    call is needed to answer this.
    """
    # Service-level rows too (item_id is the user, item_type the service): live,
    # yara's 09-26 'drive' unauthorized_client outlived 2,389 files migrated
    # after it, and sat in every failure count and chart since. Only once that
    # service is actually recorded done for the user.
    rows = db.conn.execute(
        """SELECT a.source_user, a.item_id, a.item_type FROM audit_log a
             JOIN identity_map i ON i.source_email = a.source_user
            WHERE a.status = 'FAILED' AND a.item_id = a.source_user
              AND i.status = 'DONE'""").fetchall()
    return [r for r in rows if r["item_type"] == "user"
            or r["item_type"] in db.services_done(r["source_user"])]


def resolve_users(db, rows, dry_run: bool = True) -> int:
    """Same preservation rule as resolve(): status changes, error kept."""
    if dry_run:
        return len(rows)
    for r in rows:
        db.log_audit(r["source_user"], r["item_id"], r["item_type"],
                     "SKIPPED_USER_LATER_MIGRATED",
                     "this user failed to start on an earlier pass and has "
                     "since migrated successfully")
    return len(rows)


def resolve(db, rows, status: str, note: str, dry_run: bool = True) -> int:
    """Mark failures resolved, preserving what they were.

    Not a delete. The audit row is the record that this was attempted, and a
    migration that erases its own history cannot explain itself later -- so
    the status changes and the original error is kept in the note.
    """
    if dry_run:
        return len(rows)
    n = 0
    for r in rows:
        db.log_audit(r["source_user"], r["item_id"], "acl", status, note)
        n += 1
    return n


def retry_failed_shared_drives(auth, db, settings, apply: bool = False) -> int:
    """Re-run the shared-drive migration for just the drives still missing.

    The same SharedDriveMigrator the run uses, so a retry is exactly a first
    attempt: create (fresh requestId), members, contents. Returns how many now
    have a mapping (or, dry, how many would be tried).
    """
    failed = {r["item_id"] for r in db.conn.execute(_UNMAPPED_FAILED_SHARED_DRIVES)}
    if not failed or not apply:
        return len(failed)
    import shared_drives
    fixed = 0
    for mig in shared_drives.migrators(auth, db, settings):
        for d in (d for d in mig.list_source_drives(True) if d["id"] in failed):
            mig._safe_migrate_one(d)
            if db.target_for_source_id(d["id"], ("shared_drive",)):
                db.log_audit(mig._key(d["id"]), d["id"], "shared_drive", "SUCCESS",
                             "created on a repair retry")
                fixed += 1
    return fixed


def fix_modified_times(auth, db, settings, apply: bool = False,
                       workers: int = 8, users: set[str] | None = None) -> dict:
    """Put back the modifiedTime of every migrated Drive item whose copy carries
    another -- a drift no failure row records, so it has to be looked for.

    Found by the item-by-item tally: a quarter of one 300-user run's files, native
    Docs/Sheets copied server-side, kept the copy's time. Listing both sides is
    what the tally already pays (a page per 1,000 items, not a call per file),
    then only the drifted items are written. Users side by side; each patch
    spends that user's own quota. Never raises.
    """
    import tally
    from concurrent.futures import ThreadPoolExecutor

    from resilience import retry_on_google_error

    from db import utc_now
    out = {"checked": 0, "drifted": 0, "fixed": 0, "failed": 0, "editedOnSource": 0}
    # Only users due a check: never checked, or written to since their own last one.
    # Every run ends with a repair, and re-listing all 300 users (~20 minutes) after a
    # run that touched five is work that finds nothing. Any status, not DONE only: a
    # stopped run's users are exactly the ones whose end-of-pass time check never ran.
    due = db.users_due_mtime_check()
    pairs = [(r["source_email"], r["target_email"]) for r in db.all_identities()
             if r["entity_type"] == "user" and
             (r["source_email"] in users if users is not None else r["source_email"] in due)]
    out["users"] = len(pairs)

    def one(pair) -> dict:
        got = {"checked": 0, "drifted": 0, "fixed": 0, "failed": 0, "editedOnSource": 0}
        import account_in_use
        if apply and account_in_use.in_use(auth, db, *pair):
            return got      # a newer time there is the person's own edit (lesson 210)
        started = utc_now()       # before the listing: a write during it is due next time
        call = lambda fn, **_: retry_on_google_error(max_retries=settings.max_retries)(fn)()      # noqa: E731
        try:
            src_items, tgt_items = {}, {}
            tally.count_drive(auth.source_drive(pair[0]), settings, keep=src_items)
            tally.count_drive(auth.target_drive(pair[1]), settings, keep=tgt_items)
            tgt = auth.target_drive(pair[1])
            src = auth.source_drive(pair[0])
            copied_at = dict(db.conn.execute(
                "SELECT source_id, created_at FROM id_mapping WHERE source_user=? "
                "AND type IN ('file','folder')", (pair[0],)).fetchall())
            # The source version last carried, when the ledger has it: a delta that brought an edit over
            # leaves the mapping's first-copy time behind, and an edited Sheet whose re-import lost its time
            # read as "edited after it was copied" forever (dharan, two Sheets, 25-29 Nov 2026).
            carried = dict(db.conn.execute(
                "SELECT item_id, modified_time FROM audit_log WHERE source_user=? AND item_type='file' "
                "AND status='SUCCESS' AND modified_time IS NOT NULL", (pair[0],)).fetchall())
            for sid, tid in db.mapped_ids(pair[0], ("file", "folder")).items():
                s, t = src_items.get(sid), tgt_items.get(tid)
                if t and not s:
                    # Not the user's own file -- shared in and copied into their Drive, so
                    # the owner's listing never names it (live, dharan.gov.np: two Sheets
                    # kept the copy's time through every repair). Asked for one by one.
                    try:
                        s = retry_on_google_error(max_retries=settings.max_retries)(
                            lambda f=sid: src.files().get(fileId=f, fields="modifiedTime",
                                                         supportsAllDrives=True).execute())()
                    except Exception:      # noqa: BLE001 - gone or unreadable: nothing to compare
                        s = None
                if not s or not t:
                    continue
                got["checked"] += 1
                want = s.get("modifiedTime") or ""
                if not want or want[:19] == (t.get("modifiedTime") or "")[:19]:
                    continue
                if want[:19] > (carried.get(sid) or copied_at.get(sid) or "9999")[:19]:
                    # Edited on the source AFTER it was copied: the copy's content is
                    # stale, and its time is the honest signal of that. Bringing the
                    # edit over is the delta's job (live, ward15: a Doc edited 10-22).
                    got["editedOnSource"] += 1
                    continue
                # Worked in by a colleague before its owner ever signed in: that time is their edit's (lesson 229). Most
                # drifted copies are as old as Bitport's own write, so few are asked for their versions.
                if apply and (t.get("modifiedTime") or "")[:19] > account_in_use.last_write(db, pair[0], sid) \
                        and account_in_use.copy_edited(db, tgt, call, pair[0], sid, tid):
                    continue
                got["drifted"] += 1
                if not apply:
                    continue
                try:
                    retry_on_google_error(max_retries=settings.max_retries)(
                        lambda f=tid, m=want: tgt.files().update(
                            fileId=f, body={"modifiedTime": m}, supportsAllDrives=True,
                            fields="id").execute())()
                    got["fixed"] += 1
                except Exception:      # noqa: BLE001 - a locked file, a deleted one
                    got["failed"] += 1
            if apply and not got["failed"]:
                db.record_mtime_check(pair[0], started)
        except Exception as exc:      # noqa: BLE001
            log.warning("[%s] modifiedTime check failed: %s", pair[0], exc)
        return got

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for got in pool.map(one, pairs):
            for k, v in got.items():
                out[k] += v
    return out


def restore_direct_grants(auth, db, settings, apply: bool = False,
                          workers: int = 8, users: list[str] | None = None,
                          stop=None, progress=None) -> dict:
    """Put back a direct grant a file held on top of an inherited one.

    Found by the one-to-one check: when a corpus shares at folder level the
    engine stops recreating inherited grants per file, and it skipped any
    permission with an inherited part -- so a direct grant on top of one
    (commenter on the file, reader through its folder) was dropped, and the
    target kept only the folder's reader. Fixed in the engine; this repairs
    what was migrated before. One permissions.list per migrated item, a create
    only where the source mixes the two -- not a re-grant of everything.
    Users side by side. Never raises.

    Owner and organizer grants are skipped exactly as the engine skips them.
    Live, nearly every file listed its OWNER as mixed (owner directly, writer
    through a folder), so the first run asked Drive to add each owner to their
    own file as owner: ~184,000 creates in three hours, every one a 403.
    `stop` (main.SHUTDOWN) is read between items, so Stop works without a kill.
    """
    from concurrent.futures import ThreadPoolExecutor

    from drive_engine import _role_rank
    from resilience import retry_on_google_error

    out = {"users": 0, "items": 0, "unreadable": 0, "mixed": 0, "granted": 0, "failed": 0}
    pairs = [(r["source_email"], r["target_email"]) for r in db.all_identities()
             if r["entity_type"] == "user" and r["status"] == "DONE"
             and (not users or r["source_email"].lower() in {u.lower() for u in users})]
    retry = retry_on_google_error(max_retries=settings.max_retries)

    def one(pair) -> dict:
        got = {"items": 0, "unreadable": 0, "mixed": 0, "granted": 0, "failed": 0}
        try:
            src, tgt = auth.source_drive(pair[0]), auth.target_drive(pair[1])
            for sid, tid in db.mapped_ids(pair[0], ("file", "folder")).items():
                if stop is not None and stop.is_set():
                    break
                got["items"] += 1
                try:
                    perms = every_permission(lambda t, f=sid: retry(lambda: src.permissions().list(
                        fileId=f, supportsAllDrives=True, pageToken=t,
                        fields="nextPageToken,permissions(type,role,emailAddress,domain,permissionDetails)"
                    ).execute())())
                except Exception:      # noqa: BLE001 - gone since the migration
                    got["unreadable"] += 1
                    continue
                for p in perms:
                    if p.get("role") in ("owner", "organizer", "fileOrganizer"):
                        continue
                    details = p.get("permissionDetails") or []
                    direct = [d for d in details if not d.get("inherited")]
                    if not direct or len(direct) == len(details) or p.get("type") not in ("user", "group"):
                        continue
                    email = p.get("emailAddress") or ""
                    mapped = db.resolve_identity(email) or (
                        email if email.split("@")[-1].lower() != settings.source_domain.lower() else None)
                    if not mapped:
                        continue
                    got["mixed"] += 1
                    if not apply:
                        continue
                    role = max((d.get("role") or p["role"] for d in direct), key=_role_rank)
                    try:
                        retry(lambda f=tid, b={"type": p["type"], "role": role, "emailAddress": mapped}:
                              tgt.permissions().create(fileId=f, body=b, sendNotificationEmail=False,
                                                       supportsAllDrives=True, fields="id").execute())()
                        got["granted"] += 1
                    except Exception:      # noqa: BLE001
                        got["failed"] += 1
        except Exception as exc:      # noqa: BLE001
            log.warning("[%s] direct-grant check failed: %s", pair[0], exc)
        return got

    if progress:
        progress(f"  [0/{len(pairs)}] users checked")
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for pair, got in zip(pairs, pool.map(one, pairs)):
            out["users"] += 1
            for k, v in got.items():
                out[k] += v
            if progress:
                progress(f"  [{out['users']}/{len(pairs)}] {pair[0]}: {got['items']:,} item(s), "
                         f"{got['mixed']:,} to put back, {got['granted']:,} put back, "
                         f"{got['failed']:,} failed, {got['unreadable']:,} unreadable")
    return out


DRIVE_WRITERS = ("migrate", "ab-migrate", "delta", "mirror", "run-shard")


def drive_writers_running(account_id) -> str:
    """Another live job for this account that copies into staging drives, by name; "" when none.
    This process and its parent (a shard's) do not count. Unknown = assume none: advisory."""
    if account_id is None:
        return ""
    try:
        import job_admission
        me = {os.getpid(), os.getppid()}
        for j in job_admission.list_active():
            if (str(j.get("account_id")) == str(account_id) and j.get("pid") not in me
                    and str(j.get("job_name") or "").split(":")[0] in DRIVE_WRITERS
                    and job_admission.is_live(j)):
                return f"{j['job_name']} (pid {j.get('pid')})"
    except Exception:      # noqa: BLE001 - the table may not exist (CLI, tests)
        return ""
    return ""


def clean_staging_drives(auth, db, settings, apply: bool = False) -> dict:
    """Leftover server-side staging drives on the TARGET: never shown on either tenant.

    Each user's server-side pass makes `<prefix>-<user>` on the target with the source
    user and the target user as members; a run that switched mode, or stopped, left them
    -- live (dharan, 2026-10-23) fifteen, each listed in BOTH users' Shared drives, five
    holding a copy made on 10-19 and never moved. Only this account's own users' drives,
    and only while the account is idle (a repair never overlaps a run). A file that is
    some item's mapped copy is kept and the drive with it; an unmapped copy is deleted
    only when that user's mapped copy of the same name matches it (type, and checksum or
    size); the source domain's members are removed; an empty drive is deleted. Target
    writes only. Every action is an audit row (item_type staging_cleanup)."""
    out = {"drives": 0, "deleted_drives": 0, "deleted_copies": 0, "members_removed": 0,
           "kept": [], "errors": []}
    if settings is None or not getattr(settings, "target_admin", None):
        return out                       # nothing configured to look at: nothing to do
    busy = drive_writers_running(getattr(settings, "account_id", None))
    if busy:
        # "Only while the account is idle" was a promise nothing enforced: a test arm's end-of-run
        # repair swept every user's staging drive while the account's full run was copying into
        # them (9 Nov 2026: 35 drives lost their source member, 5 were deleted, every copy after
        # that 404'd or fell back to download_upload).
        out["skipped"] = f"another Drive-writing job is running for this account: {busy}"
        return out
    prefix = f"{settings.staging_drive_prefix}-"
    src_domain = (settings.source_domain or "").lower()
    mine = {r["source_email"].split("@")[0].lower(): r for r in db.all_identities()
            if r["entity_type"] == "user" and r["target_email"]}
    try:
        adm = auth.target_drive(settings.target_admin)
        drives, token = [], None
        while True:
            r = adm.drives().list(useDomainAdminAccess=True, pageSize=100, pageToken=token,
                                  fields="nextPageToken,drives(id,name)").execute()
            drives += r.get("drives", [])
            token = r.get("nextPageToken")
            if not token:
                break
    except Exception as exc:      # noqa: BLE001
        out["errors"].append(f"could not list target shared drives: {str(exc)[:160]}")
        return out
    for drv in drives:
        name = drv.get("name") or ""
        local = name[len(prefix):].split("-")[0].lower() if name.startswith(prefix) else ""
        ident = mine.get(local)
        if not ident or name[len(prefix):].upper().startswith(("MOVE-CHECK", "BACK-")):
            continue
        out["drives"] += 1
        source_user, target_user = ident["source_email"], ident["target_email"]
        try:
            # Source members first, whatever the files hold: one file that cannot be
            # deleted used to end the drive's cleanup here, leaving a source account an
            # organizer of a target drive (live: ward4@dharan.gov.np on MIGRATION-STAGING-ward4).
            perms = adm.permissions().list(fileId=drv["id"], supportsAllDrives=True, useDomainAdminAccess=True,
                                           fields="permissions(id,emailAddress)").execute().get("permissions", [])
            for p in perms:
                if src_domain and (p.get("emailAddress") or "").lower().endswith("@" + src_domain):
                    if apply and not settings.dry_run:
                        adm.permissions().delete(fileId=drv["id"], permissionId=p["id"], supportsAllDrives=True,
                                                 useDomainAdminAccess=True).execute()
                        db.log_audit(source_user, drv["id"], "staging_cleanup", "MEMBER_REMOVED",
                                     f"{name}: {p['emailAddress']} no longer sees it")
                    out["members_removed"] += 1
            import domain_guard
            if domain_guard.protected_subject(target_user):      # nothing deletes a protected user's files
                out["kept"].append(f"{name}: {target_user} is a protected user; nothing deleted")
                continue
            member = auth.target_drive(target_user)
            items = member.files().list(corpora="drive", driveId=drv["id"], includeItemsFromAllDrives=True,
                                        supportsAllDrives=True, pageSize=1000,
                                        fields="files(id,name,mimeType,md5Checksum,size)").execute().get("files", [])
            stuck = []        # verified duplicates the member may not delete: go with the drive
            for item in items:
                if db.conn.execute("SELECT 1 FROM id_mapping WHERE target_id=?", (item["id"],)).fetchone():
                    out["kept"].append(f"{name}: {item['name']} is a mapped copy (copied, not moved)")
                    continue
                twins = [row["target_id"] for row in db.conn.execute(
                    "SELECT target_id FROM id_mapping WHERE source_user=? AND source_name=? AND type='file'",
                    (source_user, item["name"]))]
                match = None
                for tid in twins:
                    t = member.files().get(fileId=tid, supportsAllDrives=True,
                                           fields="id,mimeType,md5Checksum,size,trashed").execute()
                    if t.get("trashed") or t.get("mimeType") != item.get("mimeType"):
                        continue
                    if item.get("md5Checksum") and t.get("md5Checksum") != item["md5Checksum"]:
                        continue
                    if not item.get("md5Checksum") and item.get("size") != t.get("size"):
                        continue
                    match = tid
                    break
                if not match:
                    out["kept"].append(f"{name}: {item['name']} has no matching mapped copy")
                    continue
                if apply and not settings.dry_run:
                    try:
                        member.files().delete(fileId=item["id"], supportsAllDrives=True).execute()
                    except Exception:      # noqa: BLE001 - live: "lack the necessary license"
                        stuck.append((item, match))
                        continue
                    db.log_audit(source_user, item["id"], "staging_cleanup", "DELETED_ORPHAN_COPY",
                                 f"{name}: '{item['name']}' duplicated the mapped copy {match}")
                out["deleted_copies"] += 1
            if any(k.startswith(name + ":") for k in out["kept"]):
                continue
            if apply and not settings.dry_run:
                # Only verified duplicates can be left here, so the drive may take them along.
                adm.drives().delete(driveId=drv["id"], useDomainAdminAccess=True,
                                    allowItemDeletion=bool(stuck)).execute()
                for item, match in stuck:
                    db.log_audit(source_user, item["id"], "staging_cleanup", "DELETED_ORPHAN_COPY",
                                 f"{name}: '{item['name']}' duplicated the mapped copy {match} (deleted with its drive)")
                    out["deleted_copies"] += 1
                db.log_audit(source_user, drv["id"], "staging_cleanup", "DRIVE_DELETED",
                             f"{name}: empty" if not stuck else f"{name}: {len(stuck)} verified duplicate(s) went with it")
            out["deleted_drives"] += 1
        except Exception as exc:      # noqa: BLE001 - one drive never stops the rest
            out["errors"].append(f"{name}: {str(exc)[:160]}")
    return out


REPAIR_STEPS = ("file times", "owed shares", "leftover staging drives", "form links", "form editor", "proven link-mail holds",
                "failure survey", "contact names",
                "stale grantees and users", "shared drives", "Drive stragglers (re-walk)", "items back in colleagues' folders", "unreadable shares and comments",
                "folder grants and ACL reconcile", "stranded mail and events", "re-apply grants")


def place_unreached(auth, db, settings, apply: bool = False, final: bool = False) -> dict:
    """Put each item its owner's run copied to the root back in the colleague's folder it sat in
    on the source (drive_engine._place_later). As the item's owner first -- a file moves into the
    folder, as on the source; refused (no edit on that folder any more), or a folder they may not even
    open, the folder gets a SHORTCUT instead (_folder_shortcuts). A similar tool's client found such
    folders holding bare shortcuts their owner could not open (hr@yipl.com.np, Dec 2026); here the
    item exists first and its sharing is restored by its owner's run.

    Waits while the colleague's folder is not on the target yet, or lies in the bin there; `final`
    (end of the run) settles what never will be -- the folder's owner is outside the migration --
    as left at the root, until a run does bring that folder. After every Drive pass, a catch-up's
    too. The ledger's folder of the item is the one it is put in, so that the next catch-up sees
    it moved on, on either side: a copy somebody moved in the new Workspace stays there."""
    from config import PLACE_PENDING
    from resilience import retry_on_google_error
    call = lambda fn: retry_on_google_error(max_retries=settings.max_retries)(fn)()      # noqa: E731
    out = {"pending": 0, "moved": 0, "shortcut": 0, "at_root": 0, "errors": []}
    rows = db.conn.execute("SELECT source_user, item_id, status, error_message FROM audit_log WHERE item_type='placement' "
                           "AND status IN (?, 'SKIPPED_PARENT_NOT_MIGRATED')", (PLACE_PENDING,)).fetchall()
    binned: dict[str, bool] = {}
    for r in rows:
        owner, sid = r["source_user"], r["item_id"]
        try:
            noted = json.loads(r["error_message"] or "{}")
        except ValueError:
            noted = {}
        parent = noted.get("parent")
        settle = lambda status, note: db.log_audit(      # noqa: E731
            owner, sid, "placement", status, json.dumps({**noted, "note": note}))
        mine = db.conn.execute("SELECT target_id, type, parent_target_id FROM id_mapping WHERE source_user=? AND source_id=? "
                               "AND type IN ('file','folder','shortcut') LIMIT 1", (owner, sid)).fetchone()
        theirs = parent and next((c for c in db.copies_of(parent, ("folder",)) if c["source_user"] != owner), None)
        if not mine or not theirs:
            if r["status"] != PLACE_PENDING:
                continue
            if final and mine:
                out["at_root"] += 1
                if apply:
                    settle("SKIPPED_PARENT_NOT_MIGRATED",
                           "its source folder belongs to someone outside the migration; left in the owner's root")
            else:
                out["pending"] += 1
            continue
        if not apply:
            out["pending"] += 1
            continue
        tid, folder, refused = mine["target_id"], theirs["target_id"], lambda: settle("SKIPPED_PARENT_READ_ONLY", (      # noqa: E731
            "its owner may not write in that folder any more: it is in the owner's root, the folder has a shortcut to it"))
        if noted.get("hidden"):
            refused()
            continue
        try:
            drv = auth.target_drive(db.resolve_identity(owner) or owner)
            cur = call(lambda: drv.files().get(fileId=tid, fields="parents,name,modifiedTime", supportsAllDrives=True).execute())
            here = cur.get("parents") or [p for p in [mine["parent_target_id"]] if p]      # a folder closed to them is not shown
            if folder not in here:
                if here and mine["parent_target_id"] and mine["parent_target_id"] not in here:
                    settle("SUCCESS", "moved in the new Workspace since: it stays where they put it")
                    continue
                if folder not in binned:
                    binned[folder] = bool(call(lambda: drv.files().get(
                        fileId=folder, fields="trashed", supportsAllDrives=True).execute()).get("trashed"))
                if binned[folder]:
                    out["pending"] += 1
                    continue
                call(lambda: drv.files().update(fileId=tid, addParents=folder, removeParents=",".join(here),
                                                supportsAllDrives=True, fields="id").execute())
                if cur.get("modifiedTime"):      # Google dates a moved item at the move
                    call(lambda: drv.files().update(fileId=tid, body={"modifiedTime": cur["modifiedTime"]},
                                                    supportsAllDrives=True, fields="id").execute())
            with db.write() as conn:
                conn.execute("UPDATE id_mapping SET parent_target_id=? WHERE source_user=? AND source_id=? AND type=?",
                             (folder, owner, sid, mine["type"]))
            settle("SUCCESS", "moved into its colleague's folder, as on the source")
            out["moved"] += 1
        except Exception as exc:      # noqa: BLE001 - one item never stops the rest
            if status_of(exc) == 404:      # not shared with its owner yet
                out["pending"] += 1
            elif status_of(exc) == 403:
                refused()
            else:
                out["errors"].append(f"{owner} {sid}: {str(exc)[:160]}")
    if apply:
        _folder_shortcuts(auth, db, call, out)
    return out


def _folder_shortcuts(auth, db, call, out: dict) -> None:
    """What its owner may not put into a colleague's folder that folder shows by a shortcut: one of each, in the folder's
    current copy, and none any more once the item lies elsewhere (lesson 299). What somebody does with it there is theirs:
    one they binned is not made again, one they filed elsewhere stays."""
    from config import SHORTCUT_MIME
    people, due = {r["source_email"] for r in db.all_identities() if r["entity_type"] == "user"}, {}
    for r in db.conn.execute("SELECT source_user, item_id, error_message FROM audit_log WHERE item_type='placement' "
                             "AND status='SKIPPED_PARENT_READ_ONLY'").fetchall():
        owner, sid, parent = r["source_user"], r["item_id"], json.loads(r["error_message"] or "{}").get("parent")
        mine = next((c for c in db.copies_of(sid) if c["source_user"] == owner and not c["outdated"]), None)
        theirs = next((c for c in db.copies_of(parent or "", ("folder",)) if c["source_user"] != owner), None)
        if mine and theirs:
            due[owner, sid] = {"item": mine["target_id"], "folder": theirs["target_id"]}

    def holder(folder: str):
        r = db.conn.execute("SELECT source_user FROM id_mapping WHERE target_id=? AND type='folder'", (folder,)).fetchone()
        return auth.target_drive(db.resolve_identity(r[0]) or r[0]) if r and r[0] in people else None
    get = lambda drv, fid, fields: call(lambda: drv.files().get(fileId=fid, fields=fields, supportsAllDrives=True).execute())      # noqa: E731
    for r in db.conn.execute("SELECT source_user, item_id, error_message FROM audit_log WHERE item_type='folder_shortcut'").fetchall():
        key, was = (r["source_user"], r["item_id"]), json.loads(r["error_message"])
        sc = was.pop("shortcut")
        if due.get(key) == was:
            del due[key]
            continue
        try:
            if (drv := holder(was["folder"])) and was["folder"] in (get(drv, sc, "parents").get("parents") or []):
                call(lambda: drv.files().update(fileId=sc, body={"trashed": True}, supportsAllDrives=True, fields="id").execute())
        except Exception as exc:      # noqa: BLE001 - one never stops the rest
            if status_of(exc) != 404:
                out["errors"].append(f"{key[0]} {key[1]}: its old shortcut: {str(exc)[:140]}")
                due.pop(key, None)
                continue
        db.forget_grants(key[0], [key[1]], "folder_shortcut")
    for (owner, sid), want in due.items():
        try:
            if not (drv := holder(want["folder"])) or get(drv, want["folder"], "trashed").get("trashed"):
                continue      # who had it has left, or binned it
            # Google makes no shortcut to a shortcut: of one the folder gets its like, which only its owner can look at.
            kind = db.conn.execute("SELECT type FROM id_mapping WHERE target_id=?", (want["item"],)).fetchone()[0]
            its = get(auth.target_drive(db.resolve_identity(owner) or owner) if kind == "shortcut" else drv, want["item"],
                      "name,shortcutDetails")
            body = {"name": its["name"], "mimeType": SHORTCUT_MIME, "parents": [want["folder"]],
                    "shortcutDetails": {"targetId": (its.get("shortcutDetails") or {}).get("targetId") or want["item"]}}
            made = call(lambda: drv.files().create(body=body, supportsAllDrives=True, fields="id").execute())
        except Exception as exc:      # noqa: BLE001
            if status_of(exc) == 404:      # not shared with them yet
                out["pending"] += 1
            else:
                out["errors"].append(f"{owner} {sid}: a shortcut to it: {str(exc)[:140]}")
            continue
        db.log_audit(owner, sid, "folder_shortcut", "SUCCESS", json.dumps({"shortcut": made["id"], **want}))
        out["shortcut"] += 1


def marks_due(db, person: str, files: list[dict]) -> list[tuple[dict, str, dict]]:
    """[(the old item, its copy's id, {mark: value})] for what somebody starred or gave a colour and does not own, where the
    copy never had it.

    Both are one person's own (drive_engine.PERSONAL). Their own items bring them along; a colleague's, and what lies in a
    shared drive, are migrated once, in somebody else's name, and arrived without them, and nothing said so (lesson 269).
    Once there, they are theirs to take off. `files`: as Google lists them, with ownedByMe."""
    from drive_engine import marks
    out = []
    for f in files:
        theirs = {} if f.get("ownedByMe") else marks(f)      # an outsider's file can have a copy for each who had it: their own
        tid = db.copy_for(person, f["id"]) if theirs else None
        due = {k: v for k, v in theirs.items() if tid and db.setting_due(person, f"{k}:{tid}", True)}
        if due:
            out.append((f, tid, due))
    return out


def carry_marks(auth, db, settings, only=None) -> dict:
    """Put those on, each as the person whose it is; what is not open to them there (yet) waits for the next pass.

    After every Drive pass, for the owners' files and the shared drives are there only then. One listing a person, and nothing
    more once all are there. If Google moves the item's time with it, whoever holds the item puts that back."""
    from concurrent.futures import ThreadPoolExecutor
    from config import FOLDER_MIME
    from drive_engine import marks
    from pagination import next_page_token
    from resilience import PermanentAPIError, retry_on_google_error
    call = lambda fn: retry_on_google_error(max_retries=settings.max_retries)(fn)()      # noqa: E731
    people = [(r["source_email"], r["target_email"]) for r in db.all_identities() if r["entity_type"] == "user" and r["target_email"]]
    if getattr(settings, "source_auth", "admin") == "user":      # only who signed in can be read
        import oauth_store
        signed_in = set(oauth_store.signed_in(settings.user_token_dir))
        people = [p for p in people if p[0] in signed_in]
    off = not_there(db.conn)
    people = [p for p in people if (p[0], "drive") not in off]      # no Drive in the old Workspace, as this pass was told
    if only:
        wanted = {u.lower() for u in only}
        people = [p for p in people if p[0].lower() in wanted]

    def put_on(person: str, account: str, f: dict, tid: str, due: dict) -> int:
        mine, item, done = auth.target_drive(account), dict(fileId=tid, supportsAllDrives=True), 0
        try:
            was = call(lambda: mine.files().get(**item, fields="mimeType,starred,folderColorRgb,modifiedTime").execute())
        except PermanentAPIError:      # not shared with them there, or not yet
            return 0
        for k in [k for k in due if k not in marks(was)]:
            try:
                now = call(lambda k=k: mine.files().update(**item, body={k: due[k]}, fields="modifiedTime").execute())
            except PermanentAPIError as exc:      # said once
                db.log_audit(person, f["id"], "carried", "CARRIED_DROPPED", f"{k}: {str(exc)[:200]}")
                continue
            done += 1
            if now.get("modifiedTime") != was.get("modifiedTime"):
                owner = db.resolve_identity((f.get("owners") or [{}])[0].get("emailAddress")) or account      # an outsider's: their own copy
                holder = auth.target_drive(settings.target_admin if f.get("driveId") else owner)
                call(lambda: holder.files().update(**item, body={"modifiedTime": was["modifiedTime"]}, fields="id").execute())
        for k in due:
            db.setting_carried(person, f"{k}:{tid}", True)
        return done

    def one(pair: tuple) -> tuple[int, str]:
        done = 0
        try:
            src, token, seen, files = auth.source_drive(pair[0]), None, set(), []
            while True:
                r = call(lambda t=token: src.files().list(
                    q=f"not 'me' in owners and trashed = false and (starred = true or mimeType = '{FOLDER_MIME}')",
                    pageSize=1000, pageToken=t, spaces="drive", supportsAllDrives=True, includeItemsFromAllDrives=True,
                    fields="nextPageToken,files(id,mimeType,starred,folderColorRgb,ownedByMe,driveId,owners(emailAddress))").execute())
                files += r.get("files", [])
                token = next_page_token(r, token, seen, "Starred items and folders")
                if not token:
                    break
            for f, tid, due in marks_due(db, pair[0], files):
                done += put_on(*pair, f, tid, due)
        except Exception as exc:      # noqa: BLE001 - one person's never stop the rest
            return done, f"{pair[0]}: {str(exc)[:160]}"
        return done, ""
    with ThreadPoolExecutor(8) as pool:
        got = [] if settings.dry_run else list(pool.map(one, people))
    return {"carried": sum(n for n, _ in got), "errors": [e for _, e in got if e]}


def relink_forms(db, settings, apply: bool) -> dict:
    """Link each copied Form to its copied responses Sheet (form_relink.py), on the target.

    A browser signed in as the target admin, so it runs as its own process -- never in
    the API's -- and only with a kept admin login on the target's own domain. Without
    one the pairs stay listed for a person to relink, as before."""
    import subprocess
    import form_relink
    from scope_guard import _console_login
    done = lambda: sum(p.get("skip") == "already relinked" for p in form_relink.pairs(db))   # noqa: E731
    todo = [p for p in form_relink.pairs(db) if not p.get("skip")]
    out = {"pending": len(todo), "linked": 0, "errors": []}
    if not apply or not todo or not getattr(settings, "account_id", None):
        return out
    if not _console_login(settings, "target"):
        out["errors"].append(f"{len(todo)} form(s) to relink by hand: no kept admin login on the target")
        return out
    before = done()
    r = subprocess.run([sys.executable, form_relink.__file__, "--account", str(settings.account_id), "--apply"],
                       capture_output=True, text=True, timeout=1800)
    out["linked"] = done() - before
    if r.returncode:
        out["errors"].append("form links: " + (r.stderr or r.stdout).strip().splitlines()[-1][:200])
    return out


def edit_forms(db, settings, apply: bool) -> dict:
    """In each copied Form's editor, what the Forms API cannot carry: a file-upload question, a title's line break,
    an empty title (form_editor.py, lesson 133). A browser as the target admin, so its own process, and only with a
    kept admin login on the target; without one the Forms stay listed for a person."""
    import subprocess
    import form_editor
    from scope_guard import _console_login
    todo = form_editor.candidates(db)
    out = {"pending": len(todo), "edited": 0, "errors": []}
    if not apply or not todo or not getattr(settings, "account_id", None):
        return out
    if not _console_login(settings, "target"):
        out["errors"].append(f"{len(todo)} form(s) to fix in the editor by hand: no kept admin login on the target")
        return out
    count = lambda: db.conn.execute("SELECT COUNT(*) FROM audit_log WHERE item_type='form_editor'").fetchone()[0]   # noqa: E731
    before = count()
    r = subprocess.run([sys.executable, form_editor.__file__, "--account", str(settings.account_id), "--apply"],
                       capture_output=True, text=True, timeout=1800)
    out["edited"] = count() - before
    if r.returncode:
        out["errors"].append("form editor: " + (r.stderr or r.stdout).strip().splitlines()[-1][:200])
    return out


def clear_proven_split_holds(db, apply: bool = False) -> dict:
    """A link email held FAILED_SPLIT that the ledger itself proves is done: mapped, its receipt VERIFIED against
    that same copy, and its links rewritten (link_rewrite SUCCESS) or its content proven. The hold is history, not
    a debt: kept as a message_link row, and the message reads as delivered. Ledger only.

    a. -> b., 9 Dec 2026: a link scan that timed out (8 Dec) wrote FAILED_SPLIT over 203 emails rewritten the day
    before and verified; every count read them as owed and no pass cleared them (a mapped email is skipped), so
    they were cleared by hand. The cause is fixed (gmail_engine._scan_failed); this clears any already written."""
    out = {"held": 0, "cleared": 0, "left": 0}
    rows = db.conn.execute("SELECT source_user, item_id, error_message FROM audit_log "
                           "WHERE item_type='message' AND status='FAILED_SPLIT'").fetchall()
    out["held"] = len(rows)
    for user, mid, err in rows:
        target = db.get_target_id(user, mid, "message")
        receipt = db.conn.execute("SELECT status, target_id, evidence FROM migration_item_receipts "
                                  "WHERE source_user=? AND source_id=? AND service='gmail'", (user, mid)).fetchone() \
            if target else None
        rewritten = db.conn.execute("SELECT status, error_message FROM audit_log WHERE source_user=? AND item_id=? "
                                    "AND item_type='link_rewrite'", (user, mid)).fetchone()
        try:
            proven = bool(receipt) and json.loads(receipt[2] or "{}").get("contentProven") is True
        except ValueError:
            proven = False
        if not (receipt and receipt[0] == "VERIFIED" and receipt[1] == target
                and ((rewritten and rewritten[0] == "SUCCESS") or proven)):
            out["left"] += 1
            continue
        out["cleared"] += 1
        if apply:
            status = "DELIVERED_BY_DMS" if rewritten and "after the DMS" in (rewritten[1] or "") else "SUCCESS"
            db.log_audit(user, mid, "message_link", "LINK_SCAN_FAILED", err or "")
            db.log_audit(user, mid, "message", status, "held FAILED_SPLIT, cleared: mapped, receipt VERIFIED"
                         + ("; links rewritten" if rewritten and rewritten[0] == "SUCCESS" else "; content proven"))
    return out


def run_all(db, auth, settings, apply: bool = False,
            reconcile_limit: int | None = None,
            reapply_passes: int = 6, progress=None) -> dict:
    """Survey, then fix what can be fixed without guessing.

    Called automatically at the end of a migration, so the failure count an
    operator sees is the residue that actually needs a human rather than the
    raw total. On the live 201-user run those differed by 91,000.

    Two repairs run here and a third deliberately does not:

      - Stale grantee failures are resolved, each confirmed against the
        directory first.
      - Quota-refused ACL grants are reconciled against the target, which is
        one list call per affected FILE (not per grant) -- the 27,597 rows
        on the live ledger cover far fewer files than that.
      - Gmail label failures are NOT touched. They are repaired at their
        source in sync_labels(), and the messages are re-inserted by the
        next migrate or delta pass. Rewriting their audit rows here would
        report them fixed before the data had actually moved.

    Never raises. A repair pass that can break the migration it follows is
    worse than no repair pass.
    """
    out = {"survey": {}, "resolved": 0, "reconciled": 0, "errors": [],
           "source_gone": {"candidates": 0, "recorded": 0}, "needs_person": []}
    if apply:
        # Every repair writes to the target -- duplicates deleted, files moved, sharing changed,
        # staging drives swept. Run beside another job that writes Drive for this account, it
        # works against that job's state: a test arm's end-of-run repair emptied the full run's
        # staging drives mid-copy (9 Nov 2026). One guard here covers every caller.
        busy = drive_writers_running(getattr(settings, "account_id", None))
        if busy:
            out["skipped"] = f"another Drive-writing job is running for this account: {busy}"
            log.warning("repair skipped: %s", out["skipped"])
            return out

    def step(name):      # (index, total, name) to whoever shows this run's progress
        if progress:
            try:
                progress(REPAIR_STEPS.index(name) + 1, len(REPAIR_STEPS), name)
            except Exception:      # noqa: BLE001 - reporting never stops a repair
                pass
    # Before the failure survey, and whatever it finds: a copy carrying the wrong
    # modifiedTime is not a failure row, so a run with none still needs this.
    step("file times")
    try:
        out["mtimes"] = fix_modified_times(auth, db, settings, apply=apply)
    except Exception as exc:      # noqa: BLE001
        out["errors"].append(f"modifiedTime: {str(exc)[:160]}")
    step("owed shares")
    # Also before the survey: an owed grant is not a failure row either.
    try:
        out["owed_grants"] = reapply_owed_grants(auth, db, settings, apply=apply)
    except Exception as exc:      # noqa: BLE001
        out["errors"].append(f"owed grants: {str(exc)[:160]}")
    step("leftover staging drives")
    try:
        out["staging"] = clean_staging_drives(auth, db, settings, apply=apply)
        out["errors"].extend(out["staging"]["errors"])
    except Exception as exc:      # noqa: BLE001
        out["errors"].append(f"staging drives: {str(exc)[:160]}")
    step("form links")
    try:
        out["form_links"] = relink_forms(db, settings, apply=apply)
        out["errors"].extend(out["form_links"]["errors"])
    except Exception as exc:      # noqa: BLE001
        out["errors"].append(f"form links: {str(exc)[:160]}")
    step("form editor")
    try:
        out["form_editor"] = edit_forms(db, settings, apply=apply)
        out["errors"].extend(out["form_editor"]["errors"])
    except Exception as exc:      # noqa: BLE001
        out["errors"].append(f"form editor: {str(exc)[:160]}")
    # Source 404s have no content left to retry. Record them as gone before
    # the survey so they no longer inflate the open failure count.
    try:
        out["source_gone"] = resolve_gmail_source_gone(db, apply=apply)
    except Exception as exc:      # noqa: BLE001
        out["errors"].append(f"Gmail source-gone reconciliation: {str(exc)[:160]}")
    step("proven link-mail holds")
    try:
        out["split_holds"] = clear_proven_split_holds(db, apply=apply)
    except Exception as exc:      # noqa: BLE001
        out["errors"].append(f"link-mail holds: {str(exc)[:160]}")
    step("failure survey")
    try:
        out["survey"] = survey(db)
    except Exception as exc:      # noqa: BLE001
        out["errors"].append(f"survey: {str(exc)[:160]}")
        return out
    try:
        out["needs_person"] = run_failure_review(db)
    except Exception as exc:      # noqa: BLE001
        out["errors"].append(f"manual failure review: {str(exc)[:160]}")

    def place():
        step("items back in colleagues' folders")
        try:
            pl = place_unreached(auth, db, settings, apply=apply, final=True)
            out["placement"] = pl
            out["errors"].extend(pl["errors"])
        except Exception as exc:      # noqa: BLE001
            out["errors"].append(f"placement: {str(exc)[:160]}")
    if not out["survey"].get("total"):
        place()      # an item that waits for its folder is not a failure
        return out

    step("contact names")
    try:
        out["contacts_retried"] = retry_failed_contact_names(
            auth, db, settings, apply=apply)
    except Exception as exc:      # noqa: BLE001
        out["errors"].append(f"contact retry: {str(exc)[:160]}")

    step("stale grantees and users")
    if out["survey"].get("acl_no_account"):
        try:
            stale = stale_grantee_failures(db, auth.directory("target"))
            out["resolved"] = resolve(
                db, stale, "SKIPPED_GRANTEE_RECREATED",
                "grantee had no account when this was attempted; the account "
                "exists now, so the row describes a state that no longer holds",
                dry_run=not apply)
        except Exception as exc:      # noqa: BLE001
            out["errors"].append(f"grantee check: {str(exc)[:160]}")

    # Before the stale-user pass, which keys off status == DONE: demoting
    # first stops a user that migrated nothing from having its own failure
    # row resolved as "migrated on a later pass".
    if out["survey"].get("false_done"):
        try:
            out["demoted"] = demote_false_done(
                db, false_done_users(db), dry_run=not apply)
        except Exception as exc:      # noqa: BLE001
            out["errors"].append(f"false-done check: {str(exc)[:160]}")

    if out["survey"].get("user_stale"):
        try:
            out["users_resolved"] = resolve_users(
                db, stale_user_failures(db), dry_run=not apply)
        except Exception as exc:      # noqa: BLE001
            out["errors"].append(f"user rollup: {str(exc)[:160]}")

    # A shared-drive member FAILED under an empty key is the pre-fix no-address
    # case (a deleted account's leftover grant, sent to Google as ""). No run
    # can ever overwrite an empty key, so without this it reads as a failure
    # forever -- live, the last FAILED row on account 3.
    if apply:
        for r in db.conn.execute(
                "SELECT source_user FROM audit_log WHERE item_type='shared_drive_member' "
                "AND status='FAILED' AND item_id=''").fetchall():
            db.log_audit(r["source_user"], "", "shared_drive_member",
                         "SKIPPED_UNMAPPED_IDENTITY",
                         "member had no emailAddress (a deleted account); recorded as "
                         "FAILED before shared_drives skipped these")

    step("shared drives")
    if out["survey"].get("shared_drives"):
        try:
            out["shared_drives_retried"] = retry_failed_shared_drives(
                auth, db, settings, apply=apply)
        except Exception as exc:      # noqa: BLE001
            out["errors"].append(f"shared drives: {str(exc)[:160]}")

    step("Drive stragglers (re-walk)")
    # Before the ACL passes below: a file ACLs would apply to has to exist first,
    # and a stranded file is exactly what an ACL grant has nothing to attach to.
    if out["survey"].get("drive_stragglers") or out["survey"].get("owed_shares"):
        try:
            dr = retry_drive_stragglers(auth, db, settings, apply=apply)
            out["stragglers"] = dr["attempted"]
            out["stragglers_retried"] = dr["retried"]
            out["errors"].extend(dr["errors"])
        except Exception as exc:      # noqa: BLE001
            out["errors"].append(f"drive stragglers: {str(exc)[:160]}")

    step("mail links to files copied since")
    try:
        rl = relink_pending_mail(auth, db, settings, apply=apply)
        out["relinked_mail"] = rl["relinked"]
        out["errors"].extend(rl["errors"])
    except Exception as exc:      # noqa: BLE001
        out["errors"].append(f"relink mail: {str(exc)[:160]}")

    place()

    step("unreadable shares and comments")
    try:
        ur = retry_unreadable_reads(auth, db, settings, apply=apply)
        out["unreadable_reads"] = ur
        out["errors"].extend(ur["errors"])
    except Exception as exc:      # noqa: BLE001
        out["errors"].append(f"unreadable reads: {str(exc)[:160]}")

    # Folders first, always. Their grants are what everything inside
    # inherits, so repairing a folder can restore access to hundreds of
    # files at once -- and repairing the files first would spend the rate
    # limiter's budget on the cheaper half of the problem.
    step("folder grants and ACL reconcile")
    out["doors"] = broken_folder_grants(db)

    if out["survey"].get("acl_quota"):
        try:
            import acl_reconcile
            stats = acl_reconcile.reconcile(auth, db, settings,
                                            dry_run=not apply,
                                            limit=reconcile_limit)
            out["reconciled"] = stats.get("resolved", 0)
            out["reconcile_stats"] = stats
        except Exception as exc:      # noqa: BLE001
            out["errors"].append(f"acl reconcile: {str(exc)[:160]}")

    # Items no later pass would revisit on its own. Gmail and Calendar list
    # by the item's own date, so a message or event that failed to import is
    # never offered again unless somebody edits it -- four such rows survived
    # two runs and a repair while everything around them was retried.
    step("stranded mail and events")
    try:
        import retry_failed
        rf = retry_failed.retry(auth, db, settings, apply=apply)
        out["stranded"] = rf["messages"] + rf["events"] + rf.get("drafts", 0)
        out["stranded_retried"] = rf["retried"]
        out["errors"].extend(rf["errors"])
    except Exception as exc:          # noqa: BLE001
        out["errors"].append(f"stranded retry: {str(exc)[:160]}")
    try:
        rl = recheck_reset_leftovers(auth, db, settings, apply=apply)
        out["reset_leftovers"] = rl
        out["errors"].extend(rl["errors"])
    except Exception as exc:          # noqa: BLE001
        out["errors"].append(f"reset leftovers: {str(exc)[:160]}")

    # Reconciling answers "is this grant actually missing?" and stops there.
    # Re-applying the ones that ARE missing is a separate pass, and leaving
    # it out made "Repair" a misnomer: a live run finished with 447 failures,
    # the pass resolved 1, and the 273 grants it had just confirmed absent
    # stayed absent because nothing put them back. Folders first, since one
    # folder's grant is what everything inside it inherits.
    step("re-apply grants")
    if apply and out["survey"].get("acl_quota"):
        try:
            import acl_repair
            applied = acl_repair.repair_until_settled(
                auth, db, settings, max_passes=reapply_passes)
            out["reapplied"] = applied.get("applied", 0)
            out["reapply_passes"] = applied.get("passes", 0)
        except Exception as exc:      # noqa: BLE001
            out["errors"].append(f"acl re-apply: {str(exc)[:160]}")
    return out


def summarise(result: dict) -> str:
    """One line per thing that happened, for a migration's closing log."""
    s = result.get("survey") or {}
    m = result.get("mtimes") or {}
    times = (f"{m['fixed']:,} of {m['drifted']:,} drifted modified time(s) put back"
             if m.get("drifted") else "")
    og = result.get("owed_grants") or {}
    # Owed shares are not failure rows, so they are said even when nothing failed.
    owed = (f"{og.get('granted', 0):,} owed share(s) granted; "
            + (f"{og['covered']:,} already had access through their folder; " if og.get("covered") else "")
            + f"{og['owed'] - og.get('ready', 0):,} still waiting for the colleague's account"
            if og.get("owed") else "")
    fl = result.get("form_links") or {}
    sd = result.get("staging") or {}
    staging = (f"{sd.get('deleted_drives', 0):,} leftover staging drive(s) deleted, "
               f"{sd.get('deleted_copies', 0):,} duplicate copy(ies) in them removed, "
               f"{sd.get('members_removed', 0):,} source member(s) removed"
               + (f", {len(sd['kept'])} kept for review" if sd.get("kept") else "")
               if sd.get("drives") else "")
    forms = (f"{fl.get('linked', 0)}/{fl['pending']} form(s) relinked to their responses sheet"
             if fl.get("pending") else "")
    if not s.get("total"):
        gone = result.get("source_gone") or {}
        gone_text = (f"{gone.get('recorded', 0):,} Gmail source message(s) recorded gone"
                     if gone.get("recorded") else "")
        return "; ".join(p for p in ("no failed items recorded", gone_text, times, owed, staging, forms) if p)
    parts = [f"{s['total']:,} failed item(s)"]
    if times:
        parts.append(times)
    gone = result.get("source_gone") or {}
    if gone.get("recorded"):
        parts.append(f"{gone['recorded']:,} Gmail source message(s) recorded gone")
    if staging:
        parts.append(staging)
    if forms:
        parts.append(forms)
    if result.get("resolved"):
        parts.append(f"{result['resolved']:,} resolved (grantee recreated)")
    if owed:
        parts.append(owed)
    if result.get("reconciled"):
        parts.append(f"{result['reconciled']:,} resolved (already on target)")
    if result.get("stranded_retried"):
        parts.append(f"{result['stranded_retried']:,} stranded item(s) "
                     f"re-imported")
    contacts = result.get("contacts_retried") or {}
    if contacts.get("repaired"):
        parts.append(f"{contacts['repaired']:,}/{contacts.get('candidates', 0):,} "
                     "rejected contact(s) repaired")
    if contacts.get("remaining"):
        parts.append(f"{contacts['remaining']:,} rejected contact(s) still need attention")
    labels = result.get("verified_gmail_labels") or {}
    if labels.get("changed"):
        parts.append(f"Gmail label state aligned on {labels['changed']:,} verified email(s) "
                     f"({labels.get('labelsAdded', 0):,} added, {labels.get('labelsRemoved', 0):,} removed)")
    for e in labels.get("errors", []):
        parts.append(f"Gmail label repair needs attention: {e}")
    if result.get("shared_drives_retried"):
        parts.append(f"{result['shared_drives_retried']:,} shared drive(s) re-created")
    if result.get("stragglers_retried"):
        parts.append(f"{result['stragglers_retried']:,}/{result.get('stragglers', 0):,} "
                     f"drive straggler(s) re-copied")
    if result.get("reapplied"):
        parts.append(f"{result['reapplied']:,} grant(s) re-applied in "
                     f"{result.get('reapply_passes', 0)} pass(es)")
    for finding in result.get("needs_person") or []:
        parts.append(f"{finding['open']:,} {finding['title']} need a person: {finding['nextStep']}")
    if result.get("demoted"):
        parts.append(f"{result['demoted']:,} user(s) demoted from done "
                     f"(migrated nothing)")
    if result.get("users_resolved"):
        parts.append(f"{result['users_resolved']:,} resolved (user migrated "
                     f"on a later pass)")
    if s.get("gmail_invalid_label"):
        parts.append(f"{s['gmail_invalid_label']:,} Gmail label failure(s) "
                     f"will retry on the next pass")
    doors = result.get("doors") or {}
    if doors.get("folders"):
        parts.append(f"{doors['folders']:,} folder share(s) failed, gating "
                     f"{doors['files_behind']:,} file(s)")
    for e in result.get("errors", []):
        parts.append(f"repair step failed: {e}")
    return "; ".join(parts)
