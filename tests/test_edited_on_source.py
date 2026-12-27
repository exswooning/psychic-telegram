"""A file the client edits in the old Workspace after its copy (lesson 144): infinexcreation.com still works there, and
its "Infinex Sales&Cost" Sheet, edited after the 27 Dec catch-up, read as a copy fault -- NOT_PARITY, incident #967 --
until the next catch-up copied it. Named for what it is, never repaired, and no incident while a catch-up is scheduled."""
import sqlite3

import catch_up
import finding_repairs
import known_issues
import parity_gate
import run_watch
import verify_sample
from tests.conftest import SRC_USER, TGT_USER

CARRIED, EDITED = "2026-12-27T04:06:34Z", "2026-12-27T05:52:49Z"


def _pair(auth, db, carried=CARRIED):
    src, tgt = auth._get("source", "drive", SRC_USER), auth._get("target", "drive", TGT_USER)
    sid = src.add_binary("sales.xlsx", data=b"after the catch-up", mtime=EDITED)
    tid = tgt.add_binary("sales.xlsx", data=b"at the catch-up", mtime=CARRIED)
    db.record_mapping(SRC_USER, sid, tid, "file", source_name="sales.xlsx")
    db.log_audit(SRC_USER, sid, "file", "SUCCESS", modified_time=carried)
    return sid


def test_an_edit_after_the_copy_is_named_for_what_it_is(auth, db, settings):
    _pair(auth, db)
    item = verify_sample.Verifier(auth, db, settings, SRC_USER, TGT_USER).drive()["differences"][0]
    assert item["diffs"][0] == (f"edited on the source after the copy: {EDITED} > carried {CARRIED}; "
                                "the next catch-up copies it")
    assert known_issues.classify("drive", item) == "drive.edited_on_source"


def test_the_same_difference_with_the_source_unchanged_since_the_copy_is_a_fault(auth, db, settings):
    _pair(auth, db, carried=EDITED)                     # the ledger carried this very version: the copy is wrong
    item = verify_sample.Verifier(auth, db, settings, SRC_USER, TGT_USER).drive()["differences"][0]
    assert not any(d.startswith("edited on the source") for d in item["diffs"])
    assert known_issues.classify("drive", item) != "drive.edited_on_source"


def test_an_edit_never_explains_a_lost_share_or_a_moved_file(db, settings):
    v = verify_sample.Verifier.__new__(verify_sample.Verifier)
    v.db, v.src_user = db, SRC_USER
    db.log_audit(SRC_USER, "S1", "file", "SUCCESS", modified_time=CARRIED)
    later = {"modifiedTime": EDITED}
    assert v._edited_on_source("S1", later, ["MD5 differs: a -> b", "native Sheet structures differ"],
                               ["native Sheet structures differ"])
    assert v._edited_on_source("S1", later, ["MD5 differs: a -> b", "grant missing on the target: ['user', 'x']"],
                               []) is None
    assert v._edited_on_source("S1", later, ["folder path differs: 'A' -> 'B'"], []) is None


def test_repair_leaves_it_to_the_catch_up(auth, db, settings, identity):
    settings.source_read_only = True
    result = {"differences": [{"source": "S1", "target": "T1", "diffs": [
        f"edited on the source after the copy: {EDITED} > carried {CARRIED}; the next catch-up copies it",
        "native Sheet structures differ"]}]}
    out = finding_repairs.repair_drive(auth, db, settings, SRC_USER, result, apply=True)
    assert out["candidates"] == 0 and out["needsPerson"] == []


def _result(kind="drive.edited_on_source"):
    return {"verdict": "NOT_PARITY", "users": 1, "usersAtParity": 0, "perUser": {"c@x.example": "NOT_PARITY"},
            "unverified": [], "accepted": [], "remainder": [],
            "differences": [{"user": "c@x.example", "service": "drive", "kind": kind, "how": "auto", "item": "S1"}]}


def test_no_incident_while_a_scheduled_catch_up_will_copy_it(tmp_path, monkeypatch):
    aid = 9601
    ledger = tmp_path / "ledger.db"
    sqlite3.connect(ledger).close()
    monkeypatch.setattr(parity_gate, "HERE", tmp_path)
    monkeypatch.setattr(parity_gate, "assess", lambda *a, **k: _result())
    run_watch.open_incident(kind="parity_gate", title="Not at parity: NOT_PARITY", summary="the copy fault before",
                            account_id=aid, job_name="verify", fingerprint=f"parity_gate:{aid}", severity="warn")
    assert parity_gate.waiting_for_catch_up(_result(), aid) is False          # no schedule: it opens, as before
    catch_up.set_every(aid, 4, "boss")
    assert parity_gate.waiting_for_catch_up(_result(), aid) is True
    assert parity_gate.waiting_for_catch_up(_result("drive.native_structure"), aid) is False
    parity_gate.record(aid, str(ledger))
    assert not [i for i in run_watch.list_incidents("open", account_id=aid, limit=None)
                if i.get("fingerprint") == f"parity_gate:{aid}"]
