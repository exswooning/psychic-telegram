"""The full verify after the DMS waits while link mail is still refused (a. -> b., 7 Dec 2026: it started over 9,234
FAILED_SPLIT emails, read stale differences for every held user, and was stopped by hand)."""
import threading

import pytest

api = pytest.importorskip("api_server")
from db import MigrationDB


def _ledger(tmp_path, failed_split: int):
    path = str(tmp_path / "m.db")
    db = MigrationDB(path)
    for i in range(failed_split):
        db.log_audit("u@a.test", f"m{i}", "message", "FAILED_SPLIT", "Existing destination Message-ID has different content")
    db.close()
    return path


def test_it_waits_while_link_mail_is_refused(tmp_path, monkeypatch):
    path = _ledger(tmp_path, 3)
    started = []
    monkeypatch.setattr(api, "_account_db_path", lambda aid: path)
    monkeypatch.setattr(api, "_run_admitted", lambda *a, **k: started.append(a) or (True, "pid 1"))
    ok, why = api._start_verify_after_dms(5)
    assert not ok and "3 link email(s)" in why and started == []


def test_it_starts_when_none_is_left(tmp_path, monkeypatch):
    path = _ledger(tmp_path, 0)
    started = []
    monkeypatch.setattr(api, "_account_db_path", lambda aid: path)
    monkeypatch.setattr(api, "_run_admitted", lambda *a, **k: started.append(a) or (True, "pid 1"))
    assert api._start_verify_after_dms(5)[0] and started


def test_it_checks_the_runs_own_people_and_waits_for_the_repair_that_is_running(tmp_path, monkeypatch):
    """Without an administrator it follows the run itself, whose repair may still be going (lesson 275)."""
    path, going, order = _ledger(tmp_path, 0), threading.Event(), []
    monkeypatch.setattr(api, "_account_db_path", lambda aid: path)
    monkeypatch.setattr(api, "_run_admitted", lambda argv, aid, name, **k: order.append((name, argv[-4:])) or (True, "pid 1"))
    monkeypatch.setattr(api, "_owe", lambda aid, job, kinds: order.append((job, kinds)) or [1])
    monkeypatch.setattr(api, "_run_follow_ons", lambda aid, job, kinds, owed: [api._follow_on(k, aid) for k in kinds])
    repair = threading.Thread(target=lambda: (going.wait(5), order.append("repaired")))
    monkeypatch.setitem(api._REPAIR_THREADS, 5, repair)
    repair.start()
    people = ["a@a.test", "b@a.test"]
    assert api._start_verify_after_dms(5, people)[0]
    assert order == [("repair", ["verify-after-dms@a@a.test,b@a.test"])]      # owed, so a restart of the API does not lose it
    going.set()
    next(t for t in threading.enumerate() if t.name == "check-after-5").join(5)
    assert order[1:] == ["repaired", ("verify", ["--user", "a@a.test", "--user", "b@a.test"])]
    assert api._start_verify_after_dms(5, []) == (False, "no selected users to check")
