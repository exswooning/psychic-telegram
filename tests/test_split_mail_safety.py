import base64
import pytest
from split_mail import classify_payload, ClassificationIncomplete, reconcile_dms
from config import DEFERRED_TO_DMS
from tests.conftest import SRC_USER, TGT_USER
from tests.test_split_mail_mode import SRC_FILE, TGT_FILE, LINKED, PLAIN


def payload(text):
    return {
        "payload": {
            "mimeType": "text/plain",
            "body": {
                "data": base64.urlsafe_b64encode(text).decode(),
                "size": len(text),
            },
        }
    }


def test_changed_ids_only_and_cross_owner_lookup():
    p = classify_payload(
        payload(f"https://docs.google.com/document/d/{SRC_FILE}/edit".encode()),
        lambda x: TGT_FILE,
    )
    assert p["route"] == "ENGINE" and p["changed"] == {SRC_FILE: TGT_FILE}
    assert classify_payload(payload(b"no links"), lambda x: None)["route"] == "DMS"
    assert (
        classify_payload(
            payload(f"https://drive.google.com/file/d/{SRC_FILE}".encode()), lambda x: x
        )["route"]
        == "DMS"
    )


def test_unmapped_internal_and_unknown_are_blocked_but_positive_external_is_deferred():
    """Still blocked (operator, 2026-11-03): the DMS would carry the link unrewritten, and the live
    "unmigrated" files were a user's own with lost mappings -- fixed by re-walking, not by sending."""
    m = payload(f"https://drive.google.com/file/d/{SRC_FILE}".encode())
    assert classify_payload(m, lambda x: None)["route"] == "BLOCKED"
    assert classify_payload(m, lambda x: None, unknown=lambda x: "external")["route"] == "DMS"


def test_binary_attachment_is_not_fetched_but_external_text_part_is_checked():
    calls = []
    m = {
        "payload": {
            "mimeType": "multipart/mixed",
            "parts": [
                {
                    "mimeType": "application/octet-stream",
                    "body": {"attachmentId": "large", "size": 50000000},
                },
                {"mimeType": "text/html", "body": {"attachmentId": "text", "size": 50}},
            ],
        }
    }

    def fetch(aid):
        calls.append(aid)
        return {
            "data": base64.urlsafe_b64encode(
                f"https://drive.google.com/file/d/{SRC_FILE}".encode()
            ).decode()
        }

    assert classify_payload(m, lambda x: TGT_FILE, fetch)["route"] == "ENGINE"
    assert calls == ["text"]


@pytest.mark.parametrize(
    "m",
    [
        {},
        {"payload": {"mimeType": "text/plain", "body": {"data": "%%%"}}},
        {"payload": {"mimeType": "text/plain", "body": {"size": 100}}},
        {"payload": {"mimeType": "multipart/mixed"}},
    ],
)
def test_unread_parts_never_defer(m):
    with pytest.raises(ClassificationIncomplete):
        classify_payload(m, lambda x: None)


def test_plain_scan_reads_full_not_raw(gmail_migrator, auth, settings, db):
    settings.mail_only_with_links = True
    mid = auth.source_gmail(SRC_USER).add_message(PLAIN)
    gmail_migrator._migrate_one_message({"id": mid})
    assert [
        x["format"] for x in auth.source_gmail(SRC_USER).calls_to("messages.get")
    ] == ["full"]
    assert auth.target_gmail(TGT_USER).call_count("messages.insert") == 0
    assert db.get_audit(SRC_USER, mid, "message")["status"] == DEFERRED_TO_DMS


def test_internal_unmapped_link_blocks(gmail_migrator, auth, settings, db):
    settings.mail_only_with_links = True
    settings.rewrite_drive_links = True
    auth.source_drive(SRC_USER).store[SRC_FILE] = {
        "id": SRC_FILE,
        "owners": [{"emailAddress": SRC_USER}],
    }
    mid = auth.source_gmail(SRC_USER).add_message(LINKED)
    gmail_migrator._migrate_one_message({"id": mid})
    assert db.get_audit(SRC_USER, mid, "message")["status"] == "FAILED_SPLIT"
    assert auth.target_gmail(TGT_USER).call_count("messages.insert") == 0


def test_a_dms_copy_of_the_source_email_is_replaced_by_its_rewritten_copy(
    gmail_migrator, auth, settings, db
):
    """a. -> b., 7 Dec 2026: the DMS delivered link mail before the final run; the run refused 9,234 such copies
    (280 users FAILED) and they were rewritten by hand. A live copy that IS the source email, links and all, is now
    replaced: the rewritten one inserted and read back, then the DMS copy deleted."""
    settings.mail_only_with_links = True
    settings.rewrite_drive_links = True
    db.record_mapping(SRC_USER, SRC_FILE, TGT_FILE, "file")
    gmail_migrator._thread_purge.client = auth.target_gmail(TGT_USER)
    mid = auth.source_gmail(SRC_USER).add_message(LINKED)
    tid = auth.target_gmail(TGT_USER).add_message(LINKED)
    gmail_migrator._migrate_one_message({"id": mid})
    tgt = auth.target_gmail(TGT_USER)
    assert db.get_audit(SRC_USER, mid, "message")["status"] == "SUCCESS"
    assert tid not in tgt.messages                                         # the DMS copy is gone
    new = db.get_target_id(SRC_USER, mid, "message")
    raw = base64.urlsafe_b64decode(tgt.messages[new]["raw"] + "==").decode()
    assert TGT_FILE in raw and SRC_FILE not in raw
    assert db.get_audit(SRC_USER, mid, "link_rewrite")["status"] == "SUCCESS"


def test_a_live_copy_that_is_not_the_source_email_is_never_overwritten(
    gmail_migrator, auth, settings, db
):
    settings.mail_only_with_links = True
    settings.rewrite_drive_links = True
    db.record_mapping(SRC_USER, SRC_FILE, TGT_FILE, "file")
    gmail_migrator._thread_purge.client = auth.target_gmail(TGT_USER)
    mid = auth.source_gmail(SRC_USER).add_message(LINKED)
    tid = auth.target_gmail(TGT_USER).add_message(LINKED.replace(b"Here it is", b"The user edited this"))
    before = dict(auth.target_gmail(TGT_USER).messages[tid])
    gmail_migrator._migrate_one_message({"id": mid})
    assert db.get_audit(SRC_USER, mid, "message")["status"] == "FAILED_SPLIT"
    assert auth.target_gmail(TGT_USER).messages[tid] == before
    assert auth.target_gmail(TGT_USER).call_count("messages.insert") == 0


def test_reconciliation_only_marks_matching_messages(db, auth, settings, identity):
    a = auth.source_gmail(SRC_USER)
    b = auth.target_gmail(TGT_USER)
    good = a.add_message(PLAIN, ["INBOX"])
    bad = a.add_message(PLAIN.replace(b"plain@", b"missing@"), ["INBOX"])
    b.add_message(PLAIN, ["INBOX"])
    for mid in (good, bad):
        db.log_audit(SRC_USER, mid, "message", DEFERRED_TO_DMS)
    out = reconcile_dms(auth, db, settings, progress=lambda m: None)
    assert (
        out["verified"] == 1 and out["blocked"] == 1 and out["recordedDelivered"] == 1
    )
    assert db.get_audit(SRC_USER, bad, "message")["status"] == DEFERRED_TO_DMS
    queued = db.conn.execute(
        "SELECT item_id,detail FROM verification_repair_queue WHERE source_user=? AND item_id=?",
        (SRC_USER, bad),
    ).fetchone()
    assert queued and "dms-reconciliation" in queued["detail"]
    assert b.call_count("messages.insert") == 0 and b.call_count("messages.modify") == 0


def test_reconciliation_maps_existing_user_labels_without_writes(
    db, auth, settings, identity
):
    source = auth.source_gmail(SRC_USER)
    target = auth.target_gmail(TGT_USER)
    source.labels.append(
        {"id": "Label_src", "name": "Projects/Current", "type": "user"}
    )
    target.labels.append(
        {"id": "Label_tgt", "name": "Projects/Current", "type": "user"}
    )
    mid = source.add_message(PLAIN, ["INBOX", "Label_src"])
    target.add_message(PLAIN, ["INBOX", "Label_tgt"])
    db.log_audit(SRC_USER, mid, "message", DEFERRED_TO_DMS)
    out = reconcile_dms(auth, db, settings, progress=lambda m: None)
    assert out["verified"] == 1 and out["blocked"] == 0
    assert db.get_label_map(SRC_USER)["Label_src"] == "Label_tgt"
    assert target.call_count("labels.create") == 0
    assert target.call_count("messages.modify") == 0


def test_dms_overlap_detects_duplicate_rewritten_and_original(
    db, auth, settings, identity
):
    from link_rewrite import rewrite_raw

    settings.rewrite_drive_links = True
    db.record_mapping(SRC_USER, SRC_FILE, TGT_FILE, "file")
    mid = auth.source_gmail(SRC_USER).add_message(LINKED, ["INBOX"])
    raw = base64.urlsafe_b64encode(LINKED).decode()
    rewritten, _ = rewrite_raw(raw, lambda x: TGT_FILE)
    target = auth.target_gmail(TGT_USER)
    tid = target.add_message(base64.urlsafe_b64decode(rewritten), ["INBOX"])
    original = target.add_message(LINKED, ["INBOX"])
    db.record_mapping(SRC_USER, mid, tid, "message")
    db.log_audit(SRC_USER, mid, "message", "SUCCESS")
    import os
    os.environ["DMS_TRASH_DUPLICATES"] = "0"            # detection alone, as before the operator's choice
    try:
        out = reconcile_dms(auth, db, settings, progress=lambda m: None)
    finally:
        del os.environ["DMS_TRASH_DUPLICATES"]
    assert out["blocked"] == 1 and out["verified"] == 0
    assert "ambiguous" in out["errors"][0]["error"]
    # Operator, 16 Nov 2026: keep the better copy -- the rewritten one; the DMS's original goes to the trash.
    out = reconcile_dms(auth, db, settings, progress=lambda m: None)
    assert out["blocked"] == 0 and out["verified"] == 1
    assert "TRASH" in target.messages[original]["labelIds"] and "TRASH" not in target.messages[tid]["labelIds"]


def test_reconciliation_rejects_legacy_success_with_unmapped_internal_link(
    db, auth, settings, identity
):
    auth.source_drive(SRC_USER).store[SRC_FILE] = {
        "id": SRC_FILE,
        "owners": [{"emailAddress": SRC_USER}],
    }
    mid = auth.source_gmail(SRC_USER).add_message(LINKED, ["INBOX"])
    tid = auth.target_gmail(TGT_USER).add_message(LINKED, ["INBOX"])
    db.record_mapping(SRC_USER, mid, tid, "message")
    db.log_audit(SRC_USER, mid, "message", "SUCCESS")
    out = reconcile_dms(auth, db, settings, progress=lambda m: None)
    assert out["verified"] == 0 and out["blocked"] == 1
    assert "Unresolved Drive link mapping" in out["errors"][0]["error"]


def test_missing_message_id_uses_only_a_recorded_and_freshly_checked_target(
    db, auth, settings, identity
):
    raw = b"From: sender@example.com\r\nTo: receiver@example.com\r\nSubject: no id\r\n\r\nBody"
    mid = auth.source_gmail(SRC_USER).add_message(raw, ["INBOX"])
    target = auth.target_gmail(TGT_USER)
    tid = target.add_message(raw, ["INBOX"])
    db.log_audit(SRC_USER, mid, "message", DEFERRED_TO_DMS)
    # An unrecorded candidate is not adopted by a guess.
    out = reconcile_dms(auth, db, settings, progress=lambda m: None)
    assert out["blocked"] == 1 and out["verified"] == 0
    db.record_mapping(SRC_USER, mid, tid, "message")
    out = reconcile_dms(auth, db, settings, progress=lambda m: None)
    assert out["blocked"] == 0 and out["verified"] == 1
    assert target.call_count("messages.insert") == 0
    assert target.call_count("messages.modify") == 0
    assert (
        db.conn.execute(
            "SELECT state FROM verification_repair_queue WHERE item_id=?", (mid,)
        ).fetchone()[0]
        == "RESOLVED"
    )


def test_split_completion_waits_for_dms_but_allows_clean_handoff(
    db, auth, settings, identity
):
    from migration_checks import mailbox_completion
    import main

    settings.mail_only_with_links = True
    mid = auth.source_gmail(SRC_USER).add_message(PLAIN)
    db.log_audit(SRC_USER, mid, "message", DEFERRED_TO_DMS)
    check = mailbox_completion(auth, db, settings, SRC_USER, TGT_USER)
    assert not check["complete"] and check["handoffReady"] and check["awaitingDms"] == 1
    assert "gmail" not in main._services_that_succeeded(
        {"gmail": {"inserted": 1, "awaiting_dms": 1}}
    )
    # An item never classified cannot hide inside the handoff.
    auth.source_gmail(SRC_USER).add_message(PLAIN.replace(b"plain@", b"new@"))
    check = mailbox_completion(auth, db, settings, SRC_USER, TGT_USER)
    assert (
        not check["complete"] and not check["handoffReady"] and check["notCopied"] == 1
    )


def test_dms_reconciliation_resumes_a_waiting_user_only_after_full_coverage(
    db, auth, settings, identity
):
    db.set_identity_status(SRC_USER, "AWAITING_DMS")
    mid = auth.source_gmail(SRC_USER).add_message(PLAIN, ["INBOX"])
    auth.target_gmail(TGT_USER).add_message(PLAIN, ["INBOX"])
    db.log_audit(SRC_USER, mid, "message", DEFERRED_TO_DMS)
    out = reconcile_dms(auth, db, settings, progress=lambda m: None)
    assert out["blocked"] == 0 and out["recordedDelivered"] == 1
    assert (
        db.conn.execute(
            "SELECT status FROM identity_map WHERE source_email=?", (SRC_USER,)
        ).fetchone()[0]
        == "DONE"
    )
    assert "gmail" in db.services_done(SRC_USER)


def test_reconciliation_detects_new_unclassified_mail_before_done(
    db, auth, settings, identity
):
    db.set_identity_status(SRC_USER, "AWAITING_DMS")
    mid = auth.source_gmail(SRC_USER).add_message(PLAIN, ["INBOX"])
    auth.source_gmail(SRC_USER).add_message(PLAIN.replace(b"plain@", b"arrived@"))
    auth.target_gmail(TGT_USER).add_message(PLAIN, ["INBOX"])
    db.log_audit(SRC_USER, mid, "message", DEFERRED_TO_DMS)
    out = reconcile_dms(auth, db, settings, progress=lambda m: None)
    assert out["blocked"] == 1
    assert (
        db.conn.execute(
            "SELECT status FROM identity_map WHERE source_email=?", (SRC_USER,)
        ).fetchone()[0]
        == "BLOCKED"
    )


def test_an_encrypted_body_goes_to_the_dms_as_it_is_and_says_so():
    got = classify_payload({"payload": {"mimeType": "multipart/encrypted"}}, lambda x: None)
    assert got["route"] == "DMS" and got["encrypted"] and "encrypted" in got["why"]


def test_delivery_reports_and_attached_messages_are_walked_when_decoded():
    text = payload(f"https://docs.google.com/document/d/{SRC_FILE}/edit".encode())[
        "payload"
    ]
    msg = {
        "payload": {
            "mimeType": "multipart/report",
            "parts": [
                {
                    "mimeType": "message/delivery-status",
                    "parts": [payload(b"delivered status")["payload"]],
                },
                {"mimeType": "message/rfc822", "parts": [text]},
            ],
        }
    }
    assert classify_payload(msg, lambda x: TGT_FILE)["route"] == "ENGINE"


def test_fresh_insert_label_drift_is_corrected_inside_same_task(
    auth, db, settings, monkeypatch
):
    import domain_guard

    monkeypatch.setattr(domain_guard, "source_domains", lambda: {"tenanta.com"})
    from migration_checks import verify_written_mail
    from gmail_engine import GmailMigrator

    gm = GmailMigrator(auth, db, settings, SRC_USER, TGT_USER)
    raw = base64.urlsafe_b64encode(PLAIN).decode()
    target = auth.target_gmail(TGT_USER)
    tid = target.add_message(PLAIN, ["INBOX", "UNREAD"])
    db.record_mapping(SRC_USER, "fresh", tid, "message")
    assert verify_written_mail(
        gm, "fresh", tid, raw, ["UNREAD"], allow_label_fix=True
    ), [r["errors"] for r in db.user_verifications()]
    assert set(target.messages[tid]["labelIds"]) == {"UNREAD"}
    assert auth.source_gmail(SRC_USER).call_count("messages.modify") == 0


def test_dms_receipt_check_never_changes_labels(auth, db, settings):
    from migration_checks import verify_written_mail
    from gmail_engine import GmailMigrator

    gm = GmailMigrator(auth, db, settings, SRC_USER, TGT_USER)
    raw = base64.urlsafe_b64encode(PLAIN).decode()
    target = auth.target_gmail(TGT_USER)
    tid = target.add_message(PLAIN, ["INBOX"])
    db.record_mapping(SRC_USER, "old", tid, "message")
    assert not verify_written_mail(gm, "old", tid, raw, [])
    assert target.call_count("messages.modify") == 0


def test_inline_alignment_refuses_a_registered_source_target(
    auth, db, settings, monkeypatch
):
    import domain_guard
    from migration_checks import verify_written_mail
    from gmail_engine import GmailMigrator

    monkeypatch.setattr(
        domain_guard, "source_domains", lambda: {"tenanta.com", "tenantb.com"}
    )
    gm = GmailMigrator(auth, db, settings, SRC_USER, TGT_USER)
    target = auth.target_gmail(TGT_USER)
    tid = target.add_message(PLAIN, ["INBOX"])
    db.record_mapping(SRC_USER, "fresh", tid, "message")
    assert not verify_written_mail(
        gm,
        "fresh",
        tid,
        base64.urlsafe_b64encode(PLAIN).decode(),
        [],
        allow_label_fix=True,
    )
    assert target.call_count("messages.modify") == 0


def test_generic_retry_cannot_bypass_a_blocked_split_route(
    gmail_migrator, auth, db, settings
):
    mid = auth.source_gmail(SRC_USER).add_message(PLAIN)
    db.log_audit(SRC_USER, mid, "message", "FAILED_SPLIT", "unresolved mapping")
    settings.mail_only_with_links = False
    gmail_migrator._migrate_one_message({"id": mid})
    assert auth.target_gmail(TGT_USER).call_count("messages.insert") == 0
    assert db.get_audit(SRC_USER, mid, "message")["status"] == "FAILED_SPLIT"


def test_a_link_the_source_answers_404_for_does_not_block_the_scan(settings):
    """The source answered 404 for the file, so no run can map it: the link reads the same by
    either route, and one such message used to hold back the whole mailbox (4 of 758, 695 of 36k)."""
    import threading
    from gmail_engine import GmailMigrator
    from resilience import PermanentAPIError
    m = object.__new__(GmailMigrator)
    m.settings, m.source_user = settings, SRC_USER
    m._scan_lock, m._link_scan = threading.Lock(), {}

    def gone(fn, **kw):
        raise PermanentAPIError("HTTP 404 (notFound): File not found")
    m._retry = gone
    m.auth = type("A", (), {"source_drive": lambda self, u: None})()
    assert m._split_unknown_link("x") == "external"
    assert m._link_scan["unreachableLinks"] == 1
    m._retry = lambda fn, **kw: (_ for _ in ()).throw(PermanentAPIError("HTTP 403 (forbidden)"))
    import pytest
    with pytest.raises(PermanentAPIError):
        m._split_unknown_link("x")


BOUNCE = b"""From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>
To: a@tenanta.com
Subject: Delivery Status Notification (Failure)
MIME-Version: 1.0
Content-Type: multipart/report; report-type=delivery-status; boundary="r"

--r
Content-Type: text/plain

Your message wasn't delivered.
--r
Content-Type: message/rfc822

From: a@tenanta.com
Subject: the plan
MIME-Version: 1.0
Content-Type: multipart/mixed; boundary="m"

--m
Content-Type: text/plain

See https://drive.google.com/file/d/%s/view
--m--
--r--
"""

# What Gmail's `full` format gives for that bounce: the attached message's own parts unexpanded.
BOUNCE_FULL = {"payload": {"mimeType": "multipart/report", "parts": [
    {"mimeType": "text/plain", "body": {"size": 30, "data": base64.urlsafe_b64encode(b"Your message wasn't delivered.").decode()}},
    {"mimeType": "message/rfc822", "body": {"size": 0}, "parts": [{"mimeType": "multipart/mixed", "body": {"size": 0}}]},
]}}


def test_a_bounce_report_is_scanned_through_its_raw_bytes_and_its_hidden_link_found():
    """Live: bounce reports blocked two mailboxes' whole hand-off as "no readable parts"."""
    link = b"1" + b"A" * 32
    got = classify_payload(BOUNCE_FULL, lambda x: None, fetch_raw=lambda: BOUNCE % link)
    assert got["linkIds"] == [link.decode()] and got["route"] == "BLOCKED"      # unmapped here: blocked, not lost


def test_a_bounce_report_with_no_link_goes_to_the_dms_instead_of_blocking():
    clean = BOUNCE.replace(b"See https://drive.google.com/file/d/%s/view", b"No links here.")
    got = classify_payload(BOUNCE_FULL, lambda x: None, fetch_raw=lambda: clean)
    assert got["route"] == "DMS" and got["linkIds"] == []


def test_without_the_raw_bytes_an_unexpanded_part_still_blocks():
    with pytest.raises(ClassificationIncomplete):
        classify_payload(BOUNCE_FULL, lambda x: None)


def test_reconciliation_reads_only_the_imports_own_users(db, auth, settings, identity):
    """A one-user arm's import was reconciled against every user in the ledger (46,108 bodies
    behind a 758-message import, 15 h). Named users: only theirs are read."""
    db.log_audit(SRC_USER, "m-other", "message", DEFERRED_TO_DMS)
    out = reconcile_dms(auth, db, settings, progress=lambda m: None, users=["someone@else.example"])
    assert out["checked"] == 0
    assert auth.source_gmail(SRC_USER).call_count("messages.get") == 0


def test_identity_sources_reads_the_arms_file(tmp_path):
    import dms_migrate
    f = tmp_path / "ids.csv"
    f.write_text("source_email,target_email\naudit@s.example,audit@t.example\n")
    assert dms_migrate.identity_sources(str(f)) == ["audit@s.example"]
    assert dms_migrate.identity_sources(None) is None


def test_an_arms_reconcile_is_scoped_to_its_identity_file(monkeypatch, tmp_path):
    import dms_migrate
    import mail_completion
    import split_mail
    reads = iter(["complete"])
    monkeypatch.setattr(dms_migrate, "status", lambda *a: {"status": next(reads)})
    monkeypatch.setattr(dms_migrate.time, "sleep", lambda s: None)
    monkeypatch.setattr(mail_completion, "full_mail_check", lambda st: True)
    seen = {}
    monkeypatch.setattr(split_mail, "reconcile_dms",
                        lambda *a, **k: seen.update(k) or {"blocked": []})
    assert dms_migrate.wait_then_tally(60, 10, False, tally=False, users=["audit@s.example"]) == 0
    assert seen["users"] == ["audit@s.example"]


def test_an_attached_email_gmail_did_not_expand_is_read_from_its_raw_bytes():
    """shiv@ (account 3, 2026-11-03): 10 messages blocked on "Encapsulated message needs explicit
    inspection" -- a forwarded email whose parts Gmail left unexpanded."""
    msg = {"payload": {"mimeType": "multipart/mixed", "parts": [
        payload(b"see attached")["payload"], {"mimeType": "message/rfc822", "body": {"size": 900}}]}}
    raw = (b"From: a@x\r\nContent-Type: multipart/mixed; boundary=B\r\n\r\n--B\r\n"
           b"Content-Type: message/rfc822\r\n\r\nFrom: b@x\r\nContent-Type: text/plain\r\n\r\n"
           b"https://drive.google.com/file/d/" + SRC_FILE.encode() + b"/view\r\n--B--\r\n")
    got = classify_payload(msg, lambda x: TGT_FILE if x == SRC_FILE else None, fetch_raw=lambda: raw)
    assert got["route"] == "ENGINE" and got["changed"] == {SRC_FILE: TGT_FILE}
    with pytest.raises(ClassificationIncomplete):        # without the raw bytes it still cannot be read
        classify_payload(msg, lambda x: None)



class _Drives:
    def __init__(self, known):
        self.known = known

    def get(self, driveId, **k):
        from resilience import PermanentAPIError
        known = self.known

        class R:
            def execute(_):
                if driveId not in known:
                    raise PermanentAPIError("HTTP 404 (notFound): Shared drive not found")
                return {"id": driveId}
        return R()


def _shared_drive_link(gmail_migrator, auth, settings, drive_id, tenant_drives):
    settings.mail_only_with_links = True
    settings.rewrite_drive_links = True
    settings.source_admin = "admin@" + settings.source_domain
    src = auth.source_drive(SRC_USER)
    src.store[SRC_FILE] = {"id": SRC_FILE, "owners": [], "driveId": drive_id}
    admin_drive = auth.source_drive(settings.source_admin)
    admin_drive.drives = lambda: _Drives(tenant_drives)
    return gmail_migrator._split_unknown_link(SRC_FILE)


def test_a_link_into_another_organisations_shared_drive_is_external(gmail_migrator, auth, settings):
    """it.department@ (account 3, 2026-11-03): 3 links into a shared drive the source admin cannot
    see blocked the whole mailbox. Another organisation's drive cannot migrate; the link stands."""
    assert _shared_drive_link(gmail_migrator, auth, settings, "0AFOREIGN", tenant_drives=set()) == "external"


def test_a_link_into_the_tenants_own_shared_drive_still_blocks(gmail_migrator, auth, settings):
    assert _shared_drive_link(gmail_migrator, auth, settings, "0AOURS", tenant_drives={"0AOURS"}) == "unresolved"


def test_a_label_gmail_refiles_once_is_aligned_again_and_verified(auth, db, settings, monkeypatch):
    """Account 3, 13 Nov 2026: one look straight after the alignment failed 47 messages of one user."""
    import domain_guard
    monkeypatch.setattr(domain_guard, "source_domains", lambda: {"tenanta.com"})
    from migration_checks import verify_written_mail
    from gmail_engine import GmailMigrator
    gm = GmailMigrator(auth, db, settings, SRC_USER, TGT_USER)
    target = auth.target_gmail(TGT_USER)
    tid = target.add_message(PLAIN, ["INBOX", "UNREAD"])
    db.record_mapping(SRC_USER, "fresh", tid, "message")
    import migration_checks
    monkeypatch.setattr(migration_checks.time, "sleep", lambda s: None)
    first = {"done": False}
    # Gmail's own filing puts INBOX back once, right after the first alignment
    original_retry = gm._retry
    def retry(call, **kw):
        out = original_retry(call, **kw)
        if kw.get("label") == "gmail.inline_label_alignment" and not first["done"]:
            first["done"] = True
            target.messages[tid]["labelIds"] = ["INBOX", "UNREAD"]
        return out
    monkeypatch.setattr(gm, "_retry", retry)
    assert verify_written_mail(gm, "fresh", tid, base64.urlsafe_b64encode(PLAIN).decode(), ["UNREAD"],
                               allow_label_fix=True)
    assert set(target.messages[tid]["labelIds"]) == {"UNREAD"}
    status = db.conn.execute("SELECT status FROM migration_item_receipts WHERE source_id='fresh'").fetchone()[0]
    assert status == "VERIFIED" and not gm.stats.get("labels_pending")


def test_labels_still_settling_are_pending_not_a_failed_user(auth, db, settings, monkeypatch):
    import domain_guard
    monkeypatch.setattr(domain_guard, "source_domains", lambda: {"tenanta.com"})
    from migration_checks import verify_written_mail
    from gmail_engine import GmailMigrator
    gm = GmailMigrator(auth, db, settings, SRC_USER, TGT_USER)
    target = auth.target_gmail(TGT_USER)
    tid = target.add_message(PLAIN, ["INBOX", "UNREAD"])
    db.record_mapping(SRC_USER, "fresh", tid, "message")
    original_retry = gm._retry
    def retry(call, **kw):      # Gmail puts INBOX back after every alignment
        out = original_retry(call, **kw)
        if kw.get("label") == "gmail.inline_label_alignment":
            target.messages[tid]["labelIds"] = ["INBOX", "UNREAD"]
        return out
    monkeypatch.setattr(gm, "_retry", retry)
    import migration_checks
    monkeypatch.setattr(migration_checks.time, "sleep", lambda s: None)
    assert verify_written_mail(gm, "fresh", tid, base64.urlsafe_b64encode(PLAIN).decode(), ["UNREAD"],
                               allow_label_fix=True), "content is proven: the user is not failed for it"
    status = db.conn.execute("SELECT status FROM migration_item_receipts WHERE source_id='fresh'").fetchone()[0]
    assert status == "LABELS_PENDING" and gm.stats.get("labels_pending") == 1
    queued = db.conn.execute("SELECT COUNT(*) FROM verification_repair_queue WHERE source_user=?", (SRC_USER,)).fetchone()[0]
    assert queued, "still queued for the full verify, which repairs labels"


def test_a_scan_failure_never_overwrites_a_mapped_message(gmail_migrator, db):
    """8 Dec 2026: a link scan that timed out wrote FAILED_SPLIT over 203 emails already rewritten and verified."""
    db.log_audit(SRC_USER, "m-done", "message", "DELIVERED_BY_DMS", "delivered")
    db.record_mapping(SRC_USER, "m-done", "t-done", "message")
    gmail_migrator._scan_failed("m-done", TimeoutError("[Errno 110] Connection timed out"))
    assert db.get_audit(SRC_USER, "m-done", "message")["status"] == "DELIVERED_BY_DMS"
    assert db.get_audit(SRC_USER, "m-done", "message_link")["status"] == "LINK_SCAN_FAILED"
    gmail_migrator._scan_failed("m-new", TimeoutError("[Errno 110] Connection timed out"))
    assert db.get_audit(SRC_USER, "m-new", "message")["status"] == "FAILED_SPLIT"


def test_every_unrewritten_dms_copy_beside_ours_goes_to_the_trash(db, auth, settings, identity):
    """p194/p197, a. -> b. 9 Dec 2026: the DMS imported a spam link email twice beside our rewritten copy, and the
    reconcile handled only one extra copy -- three copies read 'ambiguous' and were cleaned by hand."""
    from link_rewrite import rewrite_raw

    settings.rewrite_drive_links = True
    db.record_mapping(SRC_USER, SRC_FILE, TGT_FILE, "file")
    mid = auth.source_gmail(SRC_USER).add_message(LINKED, ["SPAM"])
    raw = base64.urlsafe_b64encode(LINKED).decode()
    rewritten, _ = rewrite_raw(raw, lambda x: TGT_FILE)
    target = auth.target_gmail(TGT_USER)
    tid = target.add_message(base64.urlsafe_b64decode(rewritten), ["SPAM"])
    dms1 = target.add_message(LINKED, ["SPAM"])
    dms2 = target.add_message(LINKED, ["SPAM"])
    db.record_mapping(SRC_USER, mid, tid, "message")
    db.log_audit(SRC_USER, mid, "message", "SUCCESS")
    out = reconcile_dms(auth, db, settings, progress=lambda m: None)
    assert out["blocked"] == 0 and out["verified"] == 1
    assert all("TRASH" in target.messages[d]["labelIds"] for d in (dms1, dms2))
    assert "TRASH" not in target.messages[tid]["labelIds"]
