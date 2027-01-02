"""A run is scored on the services it moved: a Drive-only batch read count parity 66% against calendar, contacts and tasks
it never touched (#441/#442, a. -> b., 7 Dec 2026)."""
import json
import sqlite3

import run_report as R
from db import MigrationDB

BEGAN = "2026-12-07T06:00:00Z"


def _ledger(tmp_path, item_types):
    d = MigrationDB(str(tmp_path / "l.db"))
    with d.write() as c:
        for i, kind in enumerate(item_types):
            c.execute("INSERT INTO audit_log(source_user,item_id,item_type,status,timestamp) VALUES (?,?,?,?,?)",
                      ("u@a", f"i{i}", kind, "SUCCESS", "2026-12-07T06:10:00Z"))
        c.execute("INSERT INTO user_tally VALUES (?,?,?,?,?)", ("u@a", "u@b", "2026-12-07T06:20:00Z", 0.0, json.dumps(
            {"services": {"drive_files": {"expected": 49, "target": 49}, "drive_folders": {"expected": 25, "target": 25},
                          "calendar": {"expected": 8, "target": 0}, "contacts": {"expected": 25, "target": 0},
                          "tasks": {"expected": 20, "target": 0}}})))
        c.execute("INSERT INTO user_verification VALUES (?,?,?,?,?,?,?,?)",
                  ("u@a", "drive", "2026-12-07T06:25:00Z", "IDENTICAL", 10, 10, None, json.dumps({})))
    return d


def test_a_drive_only_run_is_scored_on_drive(tmp_path):
    d = _ledger(tmp_path, ["file", "folder"])
    out = R._run_users_fidelity(d.conn, {"startedAt": BEGAN})
    assert out["countParity"] == 1.0 and out["services"] == ["drive_files", "drive_folders"]
    d.close()


def test_a_run_that_moved_contacts_too_is_scored_on_them(tmp_path):
    d = _ledger(tmp_path, ["file", "contact"])
    out = R._run_users_fidelity(d.conn, {"startedAt": BEGAN})
    assert "contacts" in out["services"] and out["countParity"] < 1.0
    d.close()
