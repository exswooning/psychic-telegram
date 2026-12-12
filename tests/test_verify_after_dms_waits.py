"""The full verify after the DMS waits while link mail is still refused (a. -> b., 7 Dec 2026: it started over 9,234
FAILED_SPLIT emails, read stale differences for every held user, and was stopped by hand)."""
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
