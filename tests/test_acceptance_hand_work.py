"""A file no API can copy (a My Map, a Site, a Jamboard) is listed for a person, not a mapping gap: c09@ on a. -> b. was
failed five batch tries over one My Map (7 Dec 2026). What is still owed stays a gap."""
import inspect

import migration_acceptance as A
from db import MigrationDB


def test_only_what_no_api_can_copy_is_hand_work(tmp_path):
    d = MigrationDB(str(tmp_path / "l.db"))
    d.log_audit("u@a", "map", "file", "SKIPPED_UNEXPORTABLE", "file: Ward Boundary Map\nno API can copy a map")
    d.log_audit("u@a", "big", "file", "OVER_DAILY_CAP", "owed")
    d.log_audit("u@a", "bad", "file", "FAILED", "500")
    assert A._hand_work(d, "u@a", "map", "file") is True
    assert A._hand_work(d, "u@a", "big", "file") is False         # owed: it still moves
    assert A._hand_work(d, "u@a", "bad", "file") is False
    assert A._hand_work(d, "u@a", "never", "file") is False       # unknown is a gap
    d.close()


def test_the_mapping_gap_filter_uses_it():
    assert "_hand_work(self.db, self.source, sid, kind)" in inspect.getsource(A.Acceptance)
