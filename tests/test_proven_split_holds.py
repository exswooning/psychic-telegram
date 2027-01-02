"""repair.clear_proven_split_holds: a held link email the ledger proves is done is cleared; anything less stays held."""
import json

import repair
from tests.conftest import SRC_USER


def _receipt(db, mid, target, status="VERIFIED", proven=False):
    with db.write() as c:
        c.execute("CREATE TABLE IF NOT EXISTS migration_item_receipts (source_user TEXT, service TEXT, source_id TEXT, "
                  "target_id TEXT, verified_at TEXT, status TEXT, evidence TEXT)")
        c.execute("INSERT INTO migration_item_receipts VALUES (?,?,?,?,?,?,?)",
                  (SRC_USER, "gmail", mid, target, "2026-12-08T00:00:00Z", status, json.dumps({"contentProven": proven})))


def _held(db, mid, target=None):
    db.log_audit(SRC_USER, mid, "message", "FAILED_SPLIT", "Pre-delivery link scan: [Errno 110] Connection timed out")
    if target:
        db.record_mapping(SRC_USER, mid, target, "message")


def test_a_rewritten_verified_email_is_cleared_and_its_history_kept(db):
    _held(db, "m1", "t1")
    _receipt(db, "m1", "t1")
    db.log_audit(SRC_USER, "m1", "link_rewrite", "SUCCESS", "1 Drive link(s) repointed after the DMS; its copy x")
    out = repair.clear_proven_split_holds(db, apply=True)
    assert out == {"held": 1, "cleared": 1, "left": 0}
    assert db.get_audit(SRC_USER, "m1", "message")["status"] == "DELIVERED_BY_DMS"
    assert db.get_audit(SRC_USER, "m1", "message_link")["status"] == "LINK_SCAN_FAILED"


def test_a_content_proven_email_is_cleared_as_delivered(db):
    _held(db, "m2", "t2")
    _receipt(db, "m2", "t2", proven=True)
    repair.clear_proven_split_holds(db, apply=True)
    assert db.get_audit(SRC_USER, "m2", "message")["status"] == "SUCCESS"


def test_anything_short_of_proof_stays_held(db):
    _held(db, "u1")                                     # not mapped
    _held(db, "u2", "t2"); _receipt(db, "u2", "t2", status="NEEDS_RECHECK", proven=True)
    _held(db, "u3", "t3"); _receipt(db, "u3", "other", proven=True)      # receipt is about another copy
    _held(db, "u4", "t4"); _receipt(db, "u4", "t4")                       # verified, but neither rewritten nor proven
    out = repair.clear_proven_split_holds(db, apply=True)
    assert out == {"held": 4, "cleared": 0, "left": 4}
    assert all(db.get_audit(SRC_USER, m, "message")["status"] == "FAILED_SPLIT" for m in ("u1", "u2", "u3", "u4"))


def test_a_survey_changes_nothing(db):
    _held(db, "m1", "t1"); _receipt(db, "m1", "t1", proven=True)
    assert repair.clear_proven_split_holds(db, apply=False)["cleared"] == 1
    assert db.get_audit(SRC_USER, "m1", "message")["status"] == "FAILED_SPLIT"


def test_the_verify_after_the_dms_clears_proven_holds_before_it_counts_them(db, monkeypatch):
    """Lesson 9: proven holds would have kept the verify-after-DMS from starting; it clears them itself now."""
    import api_server
    _held(db, "m1", "t1")
    _receipt(db, "m1", "t1")
    db.log_audit(SRC_USER, "m1", "link_rewrite", "SUCCESS", "1 Drive link(s) repointed")
    started = []
    monkeypatch.setattr(api_server, "_account_db_path", lambda aid: db.path)
    monkeypatch.setattr(api_server, "_run_admitted", lambda argv, aid, job, then=None: started.append(job) or (True, "ok"))
    import verification_repairs
    monkeypatch.setattr(verification_repairs, "enable", lambda d, operator=False: None)
    ok, detail = api_server._start_verify_after_dms(5)
    assert ok and started == ["verify"], detail
