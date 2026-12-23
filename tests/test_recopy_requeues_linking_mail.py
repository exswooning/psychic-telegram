"""Lesson 73: a Drive file copied again gets a new target id, and mail already rewritten to the old copy kept
pointing at it (the relink redoes a message once). A re-copy now queues every mapped email that links the file."""
import json

from db import MigrationDB


def _db(tmp_path):
    d = MigrationDB(str(tmp_path / "m.db"))
    d.record_mapping("u@s.com", "F", "t1", "file")
    d.record_mapping("u@s.com", "M", "tm", "message")
    d.record_mail_links("u@s.com", "M", ["F"])
    d.record_mail_links("u@s.com", "GONE", ["F"])          # an email that is not on the target
    d.log_audit("u@s.com", "M", "link_repair", "SUCCESS", "1 link(s) needed repointing")
    return d


def _pending(d):
    return d.conn.execute("SELECT item_id, error_message FROM audit_log WHERE item_type='link_pending' "
                          "AND status='LINK_PENDING'").fetchall()


def test_a_file_copied_again_queues_the_mail_that_links_it(tmp_path):
    d = _db(tmp_path)
    d.record_mapping("u@s.com", "F", "t2", "file")
    assert [(r[0], json.loads(r[1])) for r in _pending(d)] == [("M", ["F"])]
    assert d.already_repaired("u@s.com", "M") is False      # its one redo is due again


def test_the_same_copy_recorded_again_queues_nothing(tmp_path):
    d = _db(tmp_path)
    d.record_mapping("u@s.com", "F", "t1", "file")
    assert _pending(d) == [] and d.already_repaired("u@s.com", "M") is True
