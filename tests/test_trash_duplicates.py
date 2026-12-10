"""trash_duplicates.purge: the DMS's second Trash copy of a trashed email is deleted permanently, only when it is the
unrewritten source and the kept copy is the ledger's (operator, 9 Dec 2026: 375 on a. -> b.)."""
import trash_duplicates
from tests.conftest import SRC_USER, TGT_USER

RAW = b"Message-ID: <dup-1@seed.test>\r\nSubject: old note\r\n\r\nbody\r\n"
OTHER = b"Message-ID: <dup-1@seed.test>\r\nSubject: old note\r\n\r\nsomeone edited this\r\n"


def _setup(auth, db, second=RAW, src_labels=("TRASH",), kept_labels=("TRASH",)):
    sid = auth.source_gmail(SRC_USER).add_message(RAW, list(src_labels))
    tgt = auth.target_gmail(TGT_USER)
    kept = tgt.add_message(RAW, list(kept_labels))
    dup = tgt.add_message(second, ["TRASH"])
    db.record_mapping(SRC_USER, sid, kept, "message")
    finding = {"target": dup, "messageId": "<dup-1@seed.test>", "labels": ["TRASH"]}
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


def test_a_copy_that_differs_or_a_live_source_is_left(auth, db, settings, identity):
    tgt, kept, dup, finding = _setup(auth, db, second=OTHER)
    out = trash_duplicates.purge(auth, db, settings, SRC_USER, [finding], client=_client(auth))
    assert out["deleted"] == 0 and dup in tgt.messages and out["skipped"]


def test_switched_off_it_does_nothing(auth, db, settings, identity, monkeypatch):
    monkeypatch.setenv("DMS_PURGE_TRASH_DUPLICATES", "0")
    tgt, kept, dup, finding = _setup(auth, db)
    assert trash_duplicates.purge(auth, db, settings, SRC_USER, [finding], client=_client(auth))["deleted"] == 0
    assert dup in tgt.messages
