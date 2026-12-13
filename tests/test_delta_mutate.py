"""delta_mutate: the check reads each manifest change on the target; a deletion is NAMED, never a pass or a miss; it never
writes to a government source."""
import base64
from types import SimpleNamespace

import pytest

import delta_mutate as M
from db import MigrationDB


class X:
    def __init__(self, v): self.v = v
    def execute(self): return self.v


def _db(tmp_path):
    db = MigrationDB(str(tmp_path / "l.db"))
    db.conn.execute("INSERT INTO identity_map(source_email,target_email,entity_type) VALUES('u@a.test','u@b.test','user')")
    db.conn.execute("INSERT INTO identity_map(source_email,target_email,entity_type) VALUES('v@a.test','v@b.test','user')")
    db.conn.commit()
    db.record_mapping("u@a.test", "S1", "T1", "file")
    db.record_mapping("u@a.test", "SF", "TF", "folder")
    db.record_mapping("u@a.test", "DOC1234567890abcdefghijk", "TDOC1234567890abcdefghij", "file")
    return db


def _drive(f):
    files = SimpleNamespace(get=lambda **k: X(f), export=lambda **k: X(b"doc edited on the source x"))
    return SimpleNamespace(files=lambda: files)


def test_drive_changes_pass_fail_and_a_deletion_is_named(tmp_path):
    db = _db(tmp_path)
    good = {"id": "T1", "name": "new name", "parents": ["TF"], "md5Checksum": "m2", "permissions": [
        {"emailAddress": "v@b.test", "role": "writer"}]}
    auth = SimpleNamespace(target_drive=lambda u: _drive(good))
    e = lambda **x: {"service": "drive", "user": "u@a.test", "sid": "S1", "kind": "k", "expect": x}      # noqa: E731
    assert M.check_entry(e(name="new name", md5="m2", parent_sid="SF"), auth, db) == ("PASS", "")
    assert M.check_entry(e(grantee="v@a.test", role="writer"), auth, db)[0] == "PASS"
    assert M.check_entry(e(not_grantee="v@a.test"), auth, db)[0] == "FAIL"
    assert M.check_entry(e(md5="old"), auth, db)[0] == "FAIL"
    assert M.check_entry(e(deleted=True), auth, db)[0] == "NAMED"
    assert M.check_entry({**e(name="x"), "sid": "NOPE"}, auth, db) == ("FAIL", "no copy on the target")
    assert M.check_entry({**e(), "skipped": "nothing of that shape"}, auth, db)[0] == "SKIP"


def test_new_mail_must_link_the_targets_copy_not_the_sources(tmp_path):
    db = _db(tmp_path)

    def gmail(raw):
        msgs = SimpleNamespace(list=lambda **k: X({"messages": [{"id": "g1"}]}),
                               get=lambda **k: X({"raw": base64.urlsafe_b64encode(raw.encode()).decode(), "labelIds": []}))
        return SimpleNamespace(users=lambda: SimpleNamespace(messages=lambda: msgs))
    e = {"service": "gmail", "user": "u@a.test", "kind": "link_mail", "message_id": "<m@x>", "expect": {"links_to_sid": "DOC1234567890abcdefghijk"}}
    ok = SimpleNamespace(target_gmail=lambda u: gmail("Subject: x\r\n\r\nsee https://docs.google.com/document/d/TDOC1234567890abcdefghij/edit\r\n"))
    stale = SimpleNamespace(target_gmail=lambda u: gmail("Subject: x\r\n\r\nsee https://docs.google.com/document/d/DOC1234567890abcdefghijk/edit\r\n"))
    assert M.check_entry(e, ok, db)[0] == "PASS"
    assert M.check_entry(e, stale, db) == ("FAIL", "the link still names the SOURCE's Doc")


def test_a_government_source_is_refused_before_any_write():
    import campaign_changes
    with pytest.raises(campaign_changes.Refused):
        M._guard_and_mark(SimpleNamespace(source_domain="dharan.gov.np"))


def test_a_long_writer_marks_the_guard_after_every_change_and_when_it_stops(monkeypatch):
    marks = []
    monkeypatch.setattr(M, "_guard_and_mark", lambda s: marks.append(1))
    monkeypatch.setattr(M, "_do", lambda *a, **k: {"service": "drive", "kind": "k", "user": "u", "at": "t"})
    monkeypatch.setattr(M.time, "sleep", lambda s: None)
    out = M.chaos(SimpleNamespace(source_domain="a.test"), None, ["u@a.test", "v@a.test"], "t", 0.0005, pause=0)
    assert len(marks) == len(out) + 2      # at the start, after each change, and once when it stops


def test_plain_new_mail_is_named_as_owed_to_the_dms_only_when_the_ledger_owes_it(tmp_path):
    from config import DEFERRED_TO_DMS
    db = _db(tmp_path)
    nothing = SimpleNamespace(users=lambda: SimpleNamespace(messages=lambda: SimpleNamespace(list=lambda **k: X({}))))
    auth = SimpleNamespace(target_gmail=lambda u: nothing)
    e = {"service": "gmail", "user": "u@a.test", "kind": "new_mail", "message_id": "<m@x>", "expect": {}, "at": "2026-12-08T13:53:39Z"}
    assert M.check_entry(e, auth, db)[0] == "FAIL"        # absent and not owed: lost
    db.conn.execute("INSERT INTO audit_log(source_user, item_id, item_type, status, timestamp) VALUES (?,?,?,?,?)",
                    ("u@a.test", "g1", "message", DEFERRED_TO_DMS, "2026-12-08T16:30:00Z"))
    db.conn.commit()
    assert M.check_entry(e, auth, db)[0] == "NAMED"       # absent but owed to the DMS


def test_a_change_undone_or_deleted_later_is_not_judged_alone():
    """Round a3, 12 Dec 2026: a share added then removed again, or a share removed then the file deleted, read FAIL."""
    m = [{"sid": "f1", "kind": "share_add", "expect": {"grantee": "x@a", "role": "writer"}, "at": "1"},
         {"sid": "f1", "kind": "share_remove", "expect": {"not_grantee": "x@a"}, "at": "2"},
         {"sid": "f2", "kind": "share_remove", "expect": {"not_grantee": "y@a"}, "at": "3"},
         {"sid": "f2", "kind": "delete", "at": "4"},
         {"sid": "f3", "kind": "share_add", "expect": {"grantee": "z@a", "role": "writer"}, "at": "5"}]
    assert "removed again" in M.superseded(m, 0)
    assert M.superseded(m, 1) is None
    assert "deleted on the source" in M.superseded(m, 2)
    assert M.superseded(m, 4) is None


def test_a_cancelled_event_is_never_picked_to_edit():
    """Round a3, 12 Dec 2026: the tool edited events an earlier round had cancelled; a Delta never lists those."""
    from types import SimpleNamespace as NS
    patched = []
    ev = NS(get=lambda **k: NS(execute=lambda: {"status": "cancelled"}),
            patch=lambda **k: patched.append(k) or NS(execute=lambda: {}))
    src = NS(user="u@a", cal=NS(events=lambda: ev))
    db = NS(conn=NS(execute=lambda *a: NS(fetchone=lambda: ("primary::e1",))))
    assert M.cal_edit(src, db, "t", None) is None and patched == []


def test_an_edit_to_a_cancelled_event_is_named_not_failed(monkeypatch):
    """Round a3, 12 Dec 2026: p020 and p150 edited events an earlier round had cancelled; the copy stays, by design."""
    from types import SimpleNamespace as NS
    monkeypatch.setattr(M, "_target_for", lambda db, key, types: "t1")
    cal = lambda ev: NS(events=lambda: NS(get=lambda **k: NS(execute=lambda: ev)))
    auth = NS(target_calendar=lambda u: cal({"summary": "old"}),
              source_calendar=lambda u: cal({"summary": "delta edited event a3-4", "status": "cancelled"}))
    e = {"service": "calendar", "kind": "edit_event", "sid": "primary::e1", "user": "p020@a.example",
         "expect": {"summary": "delta edited event a3-4"}}
    verdict, why = M.check_entry(e, auth, NS(resolve_identity=lambda u: "p020@b.example"))
    assert verdict == "NAMED" and "cancelled" in why
