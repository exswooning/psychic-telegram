"""trash_duplicates.purge: the DMS's second Trash copy of a trashed email is deleted permanently, only when it is the
unrewritten source and the kept copy is the ledger's (operator, 9 Dec 2026: 375 on a. -> b.)."""
import trash_duplicates
from tests.conftest import SRC_USER, TGT_USER

RAW = b"Message-ID: <dup-1@seed.test>\r\nSubject: old note\r\n\r\nbody\r\n"
OTHER = b"Message-ID: <dup-1@seed.test>\r\nSubject: old note\r\n\r\nsomeone edited this\r\n"


def _setup(auth, db, second=RAW, src_labels=("TRASH",), kept_labels=("TRASH",), dup_labels=("TRASH",)):
    sid = auth.source_gmail(SRC_USER).add_message(RAW, list(src_labels))
    tgt = auth.target_gmail(TGT_USER)
    kept = tgt.add_message(RAW, list(kept_labels))
    dup = tgt.add_message(second, list(dup_labels))
    db.record_mapping(SRC_USER, sid, kept, "message")
    finding = {"target": dup, "messageId": "<dup-1@seed.test>", "labels": list(dup_labels)}
    return tgt, kept, dup, finding


def _client(auth):
    return lambda settings, user: auth.target_gmail(user)


def test_the_second_trash_copy_is_deleted_and_recorded(auth, db, settings, identity):
    tgt, kept, dup, finding = _setup(auth, db)
    out = trash_duplicates.purge(auth, db, settings, SRC_USER, [finding], client=_client(auth))
    assert out["deleted"] == 1, out
    assert dup not in tgt.messages and kept in tgt.messages
    assert db.conn.execute("SELECT COUNT(*) FROM audit_log WHERE item_type='dms_duplicate' "
                           "AND status='DELETED'").fetchone()[0] == 1


def test_a_spam_pair_is_purged_like_a_trash_pair(auth, db, settings, identity):
    # a. -> b., 12 Dec: the DMS imported 1,247 spam emails twice into the target's Spam.
    tgt, kept, dup, finding = _setup(auth, db, src_labels=("SPAM",), kept_labels=("SPAM",), dup_labels=("SPAM",))
    out = trash_duplicates.purge(auth, db, settings, SRC_USER, [finding], client=_client(auth))
    assert out["deleted"] == 1, out
    assert dup not in tgt.messages and kept in tgt.messages


def test_a_third_spam_copy_from_a_later_dms_run_is_purged_too(auth, db, settings, identity):
    # a. -> b., 13 Dec: the P5.7 DMS catch-up imported the same spam a third time.
    tgt, kept, dup, finding = _setup(auth, db, src_labels=("SPAM",), kept_labels=("SPAM",), dup_labels=("SPAM",))
    third = tgt.add_message(RAW, ["SPAM"])
    findings = [finding, {**finding, "target": third}]
    out = trash_duplicates.purge(auth, db, settings, SRC_USER, findings, client=_client(auth))
    assert out["deleted"] == 2, out
    assert dup not in tgt.messages and third not in tgt.messages and kept in tgt.messages


def test_a_spam_copy_of_a_live_source_email_is_left(auth, db, settings, identity):
    tgt, kept, dup, finding = _setup(auth, db, src_labels=("INBOX",), kept_labels=("SPAM",), dup_labels=("SPAM",))
    out = trash_duplicates.purge(auth, db, settings, SRC_USER, [finding], client=_client(auth))
    assert out["deleted"] == 0 and dup in tgt.messages


def test_a_copy_that_differs_or_a_live_source_is_left(auth, db, settings, identity):
    tgt, kept, dup, finding = _setup(auth, db, second=OTHER)
    out = trash_duplicates.purge(auth, db, settings, SRC_USER, [finding], client=_client(auth))
    assert out["deleted"] == 0 and dup in tgt.messages and out["skipped"]


def test_switched_off_it_does_nothing(auth, db, settings, identity, monkeypatch):
    monkeypatch.setenv("DMS_PURGE_TRASH_DUPLICATES", "0")
    tgt, kept, dup, finding = _setup(auth, db)
    assert trash_duplicates.purge(auth, db, settings, SRC_USER, [finding], client=_client(auth))["deleted"] == 0
    assert dup in tgt.messages


def _trashed(auth, db, kept_labels=("INBOX",), dup_labels=("TRASH",), map_kept=True):
    """A copy the reconcile trashed (keep-one): its ledger line names it."""
    sid = auth.source_gmail(SRC_USER).add_message(RAW, ["INBOX"])
    tgt = auth.target_gmail(TGT_USER)
    kept = tgt.add_message(RAW, list(kept_labels))
    dup = tgt.add_message(RAW, list(dup_labels))
    if map_kept:
        db.record_mapping(SRC_USER, sid, kept, "message")
    db.log_audit(SRC_USER, sid, "dms_duplicate", "TRASHED",
                 f"kept the other copy; trashed {dup}, the DMS's second copy of the source email (recoverable 30 days)")
    return tgt, kept, dup


def test_a_copy_the_reconcile_trashed_is_deleted_and_recorded(auth, db, settings, identity):
    tgt, kept, dup = _trashed(auth, db)
    out = trash_duplicates.purge_trashed(auth, db, settings, SRC_USER, client=_client(auth))
    assert out["deleted"] == 1, out
    assert dup not in tgt.messages and kept in tgt.messages
    assert db.conn.execute("SELECT status FROM audit_log WHERE item_type='dms_duplicate'").fetchone()[0] == "DELETED"
    assert trash_duplicates.purge_trashed(auth, db, settings, SRC_USER, client=_client(auth))["listed"] == 0


def test_a_restored_copy_or_one_with_no_mapped_twin_is_left(auth, db, settings, identity):
    tgt, kept, dup = _trashed(auth, db, dup_labels=("INBOX",))
    out = trash_duplicates.purge_trashed(auth, db, settings, SRC_USER, client=_client(auth))
    assert out["deleted"] == 0 and dup in tgt.messages and "taken out of the Trash since" in out["skipped"]


def test_no_mapped_copy_left_means_no_delete(auth, db, settings, identity):
    tgt, kept, dup = _trashed(auth, db, map_kept=False)
    out = trash_duplicates.purge_trashed(auth, db, settings, SRC_USER, client=_client(auth))
    assert out["deleted"] == 0 and dup in tgt.messages and out["skipped"]


def test_a_trashed_copy_now_in_spam_is_deleted_too(auth, db, settings, identity):
    tgt, kept, dup = _trashed(auth, db, dup_labels=("SPAM", "CATEGORY_PERSONAL"))
    out = trash_duplicates.purge_trashed(auth, db, settings, SRC_USER, client=_client(auth))
    assert out["deleted"] == 1 and dup not in tgt.messages and kept in tgt.messages
