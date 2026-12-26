import copy

import pytest
import gmail_engine as G
import repair
import verify_sample as V
from tests.conftest import SRC_USER, TGT_USER


def report(auth, db, settings):
    return V.run(auth, db, settings, [SRC_USER], ("gmail",), progress=lambda _: None)


def test_unmapped_source_mail_is_detected_even_with_no_failure_row(auth, db, settings, identity):
    sid = auth.source_gmail(SRC_USER).add_message(b"Message-ID: <lost@test>\r\nSubject: old\r\n\r\nbody", ["SENT"])
    r = report(auth, db, settings)
    assert r["verdict"] != "IDENTICAL"
    assert any(i["id"] == sid and i["status"] == "UNMAPPED_SOURCE"
               for i in r["users"][SRC_USER]["gmail"]["notCopied"])


def test_recovery_copies_only_missing_messages_and_keeps_source_unchanged(auth, db, settings, identity, monkeypatch):
    import domain_guard
    monkeypatch.setattr(domain_guard, "source_domains", lambda: {settings.source_domain})
    settings.source_read_only = True
    settings.mail_workers = 2
    src = auth.source_gmail(SRC_USER)
    src.add_message(b"Message-ID: <first@test>\r\nSubject: first\r\n\r\none", ["INBOX"])
    G.GmailMigrator(auth, db, settings, SRC_USER, TGT_USER).run()
    sid = src.add_message(b"Message-ID: <lost@test>\r\nSubject: old\r\n\r\nbody", ["INBOX"])
    before = copy.deepcopy(src.messages)
    settings.redo_unrewritten_links = True
    settings.mail_only_with_links = True
    settings.sample_limit = 1
    r = report(auth, db, settings)
    got = repair.repair_verified_missing_mail(auth, db, settings, r, apply=True)
    assert got["mapped"] == 1 and not got["errors"], got
    assert db.get_target_id(SRC_USER, sid, "message")
    assert src.messages == before
    assert len(auth.target_gmail(TGT_USER).messages) == 2
    assert repair.repair_verified_missing_mail(auth, db, settings, r, apply=True)["mapped"] == 1
    assert len(auth.target_gmail(TGT_USER).messages) == 2
    assert report(auth, db, settings)["verdict"] == "IDENTICAL"


def test_mapping_loss_adopts_existing_copy_without_duplicate(auth, db, settings, identity, monkeypatch):
    import domain_guard
    monkeypatch.setattr(domain_guard, "source_domains", lambda: {settings.source_domain})
    settings.source_read_only = True
    sid = auth.source_gmail(SRC_USER).add_message(b"Message-ID: <landed@test>\r\nSubject: exists\r\n\r\nsame", ["INBOX"])
    G.GmailMigrator(auth, db, settings, SRC_USER, TGT_USER).run()
    tid = db.get_target_id(SRC_USER, sid, "message")
    db.forget_mapping(SRC_USER, sid, "message")
    r = report(auth, db, settings)
    got = repair.repair_verified_missing_mail(auth, db, settings, r, apply=True)
    assert not got["errors"] and db.get_target_id(SRC_USER, sid, "message") == tid
    assert len(auth.target_gmail(TGT_USER).messages) == 1


def test_a_slow_message_does_not_block_repair_of_the_next_group(
        auth, db, settings, identity, monkeypatch):
    from threading import Event

    settings.source_read_only = True
    settings.mail_workers = 2
    # With two workers the old wave ended at d. The fast worker can reach e
    # while a still waits only if the queue is replenished as work completes.
    reached_next_group = Event()
    ids = ["a", "b", "c", "d", "e"]
    scope = {"users": {SRC_USER: {"gmail": {"notCopied": [
        {"id": mid, "type": "message", "status": "UNMAPPED_SOURCE"} for mid in ids]}}}}

    def copy_one(migrator, ref):
        mid = ref["id"]
        if mid == "a":
            assert reached_next_group.wait(3), "the slow item blocked the next group"
        if mid == "e":
            reached_next_group.set()
        migrator.db.record_mapping(SRC_USER, mid, "target-" + mid, "message")

    monkeypatch.setattr(G.GmailMigrator, "_migrate_one_message", copy_one)
    monkeypatch.setattr(G.GmailMigrator, "sync_labels", lambda self: None)
    got = repair.repair_verified_missing_mail(auth, db, settings, scope, apply=True)

    assert got == {"candidates": 5, "attempted": 5, "mapped": 5, "errors": []}
    assert [db.get_target_id(SRC_USER, mid, "message") for mid in ids] == ["target-" + mid for mid in ids]


def test_recovery_stop_keeps_finished_work_and_does_not_start_another_message(
        auth, db, settings, identity, monkeypatch):
    from threading import Event

    settings.source_read_only = True
    settings.mail_workers = 1
    stopped = Event()
    ids = ["a", "b", "c"]
    scope = {"users": {SRC_USER: {"gmail": {"notCopied": [
        {"id": mid, "type": "message", "status": "UNMAPPED_SOURCE"} for mid in ids]}}}}

    def check_stop():
        if stopped.is_set():
            raise V.VerificationCancelled("test stop")

    def copy_one(migrator, ref):
        mid = ref["id"]
        migrator.db.record_mapping(SRC_USER, mid, "target-" + mid, "message")
        stopped.set()

    monkeypatch.setattr(V, "_stop_check", check_stop)
    monkeypatch.setattr(G.GmailMigrator, "_migrate_one_message", copy_one)
    monkeypatch.setattr(G.GmailMigrator, "sync_labels", lambda self: None)
    with pytest.raises(V.VerificationCancelled, match="test stop"):
        repair.repair_verified_missing_mail(auth, db, settings, scope, apply=True)

    assert [db.get_target_id(SRC_USER, mid, "message") for mid in ids] == ["target-a", None, None]


def test_draft_recovery_stops_before_repeated_destination_scan(auth, db, settings, identity, monkeypatch):
    import draft_recovery

    settings.source_read_only = True
    monkeypatch.setattr(draft_recovery, "MAX_DUPLICATE_READS", 2)
    src, tgt = auth.source_gmail(SRC_USER), auth.target_gmail(TGT_USER)
    ids = [src.add_draft(f"Subject: {i}\r\n\r\nsource draft".encode()) for i in range(2)]
    existing = tgt.add_draft(b"Subject: Existing\r\n\r\nkeep this draft")
    before_source, before_existing = copy.deepcopy(src.drafts), copy.deepcopy(tgt.drafts[existing])
    result = {"notCopied": [{"type": "draft", "status": "UNMAPPED_SOURCE", "id": i} for i in ids]}
    log = []

    got = draft_recovery.recover(auth, db, settings, SRC_USER, result, log.append)

    assert got["duplicateReads"] == 1 and got["mapped"] == 1
    assert got["errors"] and "2-read limit" in got["errors"][0]
    assert any("require review" in line for line in log)
    assert db.get_target_id(SRC_USER, ids[0], "draft")
    assert not db.get_target_id(SRC_USER, ids[1], "draft")
    assert src.drafts == before_source and tgt.drafts[existing] == before_existing
    assert len(tgt.drafts) == 2


def test_draft_recovery_never_creates_after_duplicate_scan_takes_too_long(
        auth, db, settings, identity, monkeypatch):
    from types import SimpleNamespace
    import draft_recovery
    from tests.fakes import _GmailDrafts

    settings.source_read_only = True
    src, tgt = auth.source_gmail(SRC_USER), auth.target_gmail(TGT_USER)
    sid = src.add_draft(b"Subject: Source\r\n\r\nsource draft")
    tgt.add_draft(b"Subject: Existing\r\n\r\nkeep this draft")
    before = copy.deepcopy(tgt.drafts)
    now = [0]
    monkeypatch.setattr(draft_recovery, "time", SimpleNamespace(monotonic=lambda: now[0]))
    original = _GmailDrafts._get

    def slow_get(self, **kwargs):
        if self.s is tgt:
            now[0] += draft_recovery.DUPLICATE_SCAN_SECONDS
        return original(self, **kwargs)

    monkeypatch.setattr(_GmailDrafts, "_get", slow_get)
    result = {"notCopied": [{"type": "draft", "status": "UNMAPPED_SOURCE", "id": sid}]}
    got = draft_recovery.recover(auth, db, settings, SRC_USER, result, lambda _: None)
    assert got["mapped"] == 0 and "time limit" in got["errors"][0]
    assert not db.get_target_id(SRC_USER, sid, "draft")
    assert tgt.drafts == before and not tgt.calls_to("drafts.create")


@pytest.mark.parametrize("unsafe", ["domain", "writable-source", "dry-run"])
def test_recovery_refuses_unsafe_configuration(auth, db, settings, identity, monkeypatch, unsafe):
    import domain_guard
    monkeypatch.setattr(domain_guard, "source_domains", lambda: {settings.source_domain})
    settings.source_read_only = unsafe != "writable-source"
    if unsafe == "domain":
        settings.target_domain = settings.source_domain
    settings.dry_run = unsafe == "dry-run"
    sid = auth.source_gmail(SRC_USER).add_message(b"Message-ID: <safe@test>\r\n\r\nbody")
    r = report(auth, db, settings)
    got = repair.repair_verified_missing_mail(auth, db, settings, r, apply=True)
    assert got["mapped"] == 0 and not auth.target_gmail(TGT_USER).messages


def test_source_inventory_failure_cannot_pass(auth, db, settings, identity, monkeypatch):
    original = V.Verifier._list_all
    def fail(self, service, side="target"):
        if side == "source":
            raise RuntimeError("inventory unavailable")
        return original(self, service, side)
    monkeypatch.setattr(V.Verifier, "_list_all", fail)
    got = report(auth, db, settings)
    assert got["verdict"] == "INCOMPLETE"
    assert any("full source mailbox coverage" in e for e in got["users"][SRC_USER]["gmail"]["errors"])


def test_existing_message_id_with_different_content_is_not_adopted_or_duplicated(auth, db, settings, identity, monkeypatch):
    import domain_guard
    import retry_failed
    monkeypatch.setattr(domain_guard, "source_domains", lambda: {settings.source_domain})
    settings.source_read_only = True
    sid = auth.source_gmail(SRC_USER).add_message(b"Message-ID: <collision@test>\r\n\r\nsource")
    target = auth.target_gmail(TGT_USER)
    target.add_message(b"Message-ID: <collision@test>\r\n\r\nDIFFERENT")
    before = copy.deepcopy(target.messages)
    got = repair.repair_verified_missing_mail(auth, db, settings, report(auth, db, settings), apply=True)
    assert got["errors"] and got["mapped"] == 0
    retried = retry_failed.retry(auth, db, settings, apply=True, users={SRC_USER}, item_types=("message",))
    assert retried["retried"] == 0
    assert db.get_audit(SRC_USER, sid, "message")["status"] == "FAILED"
    assert not db.get_target_id(SRC_USER, sid, "message")
    assert target.messages == before


def test_stopped_mail_run_returns_interrupted_without_draft_or_settings_writes(auth, db, settings, identity, monkeypatch):
    gm = G.GmailMigrator(auth, db, settings, SRC_USER, TGT_USER)
    monkeypatch.setattr(G, "shutdown_requested", lambda: True)
    monkeypatch.setattr(gm, "_migrate_drafts", lambda: pytest.fail("Stopped run must not continue into draft writes"))
    assert gm.run()["interrupted"] is True


def test_legacy_partial_mail_does_not_count_as_service_complete(db):
    import main
    db.log_audit(SRC_USER, "one-of-many", "message", "SUCCESS")
    assert not main._services_already_done(db, {"status": "DONE", "source_email": SRC_USER}, {"gmail"})
    assert main._services_that_succeeded({"gmail": {"inserted": 1811, "interrupted": True}}) == []


def test_drafts_are_inventoried_once_and_unmapped_draft_is_explicit(auth, db, settings, identity):
    did = auth.source_gmail(SRC_USER).add_draft(b"Subject: draft\r\n\r\nunsent")
    got = report(auth, db, settings)["users"][SRC_USER]["gmail"]["notCopied"]
    assert [(i["type"], i["id"]) for i in got] == [("draft", did)]
    G.GmailMigrator(auth, db, settings, SRC_USER, TGT_USER).run()
    assert not report(auth, db, settings)["users"][SRC_USER]["gmail"]["notCopied"]


def test_retained_source_protection_cannot_be_deleted_or_role_flipped():
    import sqlite3
    from pathlib import Path
    c = sqlite3.connect(":memory:")
    c.executescript("CREATE TABLE tenant_configs(side TEXT, domain TEXT); CREATE TABLE superseded_configs(side TEXT,domain TEXT);")
    c.execute("INSERT INTO tenant_configs VALUES('source','dharan.gov.np')")
    c.executescript((Path(__file__).parents[1] / "migrations/013_source_domain_protections.sql").read_text())
    c.execute("UPDATE tenant_configs SET side='target'")
    c.execute("DELETE FROM tenant_configs")
    assert c.execute("SELECT domain FROM source_domain_protections").fetchall() == [("dharan.gov.np",)]
    for sql in ["DELETE FROM source_domain_protections", "UPDATE source_domain_protections SET domain='other'"]:
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(sql)


def test_source_protection_refuses_cross_account_target_unless_declared_a_sandbox(monkeypatch):
    """Any domain ever configured as a source stays refused from every account; only an
    operator's declared sandbox lifts it (the operator's rule, 2026-10-23), and never
    for a government domain."""
    import domain_guard as guard
    monkeypatch.setattr(guard, "source_domains", lambda: {"source.example", "dharan.gov.np"})
    monkeypatch.setattr(guard, "revocations", lambda: {})
    with pytest.raises(ValueError, match="source domain"):
        guard.require_not_source("source.example", "different-source.example")
    monkeypatch.setattr(guard, "revocations", lambda: {"source.example": {"reason": "sandbox"},
                                                        "dharan.gov.np": {"reason": "never"}})
    guard.require_not_source("source.example", "different-source.example")       # declared: allowed
    with pytest.raises(ValueError, match="government"):
        guard.require_not_source("dharan.gov.np", "different-source.example")
    with pytest.raises(ValueError, match="government"):
        guard.revoke("dharan.gov.np", "op", "try")


def test_orphaned_verification_is_interrupted_only_when_disabled_and_owner_dead(db, monkeypatch):
    import verification_repairs as R
    R.enable(db, operator=True)          # a claim needs the policy on (an operator's pause holds, 11 Nov)
    assert R._claim(db, SRC_USER, "finding")
    run = db.repair_started()
    # Align timestamps as in the observed abandoned callback.
    with db.write() as c:
        c.execute("UPDATE repair_runs SET started_at=(SELECT started_at FROM verification_repairs)")
    R.pause(db)                          # the operator stops verification while the repair runs
    assert R.reconcile_stopped_verification(db) == 0  # current process lives
    monkeypatch.setattr(R, "_alive", lambda pid: False)
    R.enable(db, operator=True)          # an explicit resume; an automatic one leaves the pause
    assert R.reconcile_stopped_verification(db) == 0
    R.pause(db)
    assert R.reconcile_stopped_verification(db) == 1
    assert db.conn.execute("SELECT state FROM verification_repairs").fetchone()[0] == "INTERRUPTED"
    assert db.conn.execute("SELECT finished_at FROM repair_runs WHERE id=?", (run,)).fetchone()[0]


def test_link_mail_held_by_a_fixed_check_is_recovered_but_owner_waiting_mail_is_not(auth, db, settings, identity):
    """info@s. held 819 messages behind the old 404 link check (fixed in e1a935f) and the
    repair never took them. Mail whose link's OWNER is not migrated yet must keep waiting:
    delivering it would leave the link pointing at the source."""
    held = [{"id": "m404", "type": "message", "error": "Pre-delivery link scan: HTTP 404 (notFound): ..."},
            {"id": "mbounce", "type": "message", "error": "Pre-delivery link scan: Multipart body has no readable parts"},
            {"id": "mowner", "type": "message", "error": "Pre-delivery link scan: Unresolved Drive link mapping: 1abc"}]
    r = {"users": {SRC_USER: {"gmail": {"notCopied": held}}}}
    got = repair.repair_verified_missing_mail(auth, db, settings, r, apply=False)
    assert got["candidates"] == 2


def test_mail_owed_to_the_dms_is_copied_only_once_named_lost_by_it(auth, db, settings, identity, monkeypatch):
    """t11, a. -> b., 14 Dec 2026: 4 emails owed to the DMS were deleted on the target by a reset after the import, and
    the DMS never imports one twice. The gap repair (lost_by_dms) copies them; any other recovery still leaves owed mail."""
    import domain_guard
    from config import DEFERRED_TO_DMS
    monkeypatch.setattr(domain_guard, "source_domains", lambda: {settings.source_domain})
    settings.source_read_only = True
    sid = auth.source_gmail(SRC_USER).add_message(b"Message-ID: <owed@test>\r\nSubject: owed\r\n\r\nbody", ["INBOX"])
    db.log_audit(SRC_USER, sid, "message", DEFERRED_TO_DMS, "no changed Drive link; awaiting verified DMS delivery")
    import mail_completion
    r = {"users": {SRC_USER: {"gmail": {"notCopied": [{"id": sid, "type": "message", "status": "UNMAPPED_SOURCE"}]}}}}
    assert repair.repair_verified_missing_mail(auth, db, settings, r, apply=True)["mapped"] == 0
    assert not db.get_target_id(SRC_USER, sid, "message")
    got = mail_completion._repair_missing(auth, db, settings, SRC_USER, [sid])
    assert got["mapped"] == 1 and not got["errors"], got
    assert db.get_target_id(SRC_USER, sid, "message")


def test_drafts_it_leaves_are_named_not_hidden_behind_copied_0_no_errors(db, settings):
    """Lesson 87: drafts were skipped silently and the repair read "copied 0, no errors"."""
    import repair
    report = {"users": {"u@s.com": {"gmail": {"notCopied": [{"id": "d1", "type": "draft"}, {"id": "d2", "type": "draft"}]}}}}
    out = repair.repair_verified_missing_mail(None, db, settings, report, apply=False)
    assert out["draftsLeft"] == 2 and "2 draft(s) not copied" in out["notes"][0] and out["errors"] == []
