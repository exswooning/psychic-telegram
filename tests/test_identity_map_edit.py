"""The User map page reads and edits one migration's identity map by hand (22 Dec 2026)."""
import sqlite3

from db import MigrationDB, bulk_seed_identities
from tests.test_control_plane import ADMIN, cp  # noqa: F401 -- cp is a fixture

REASON = {"reason": "hand-drawn wires"}


def _setup(cp, monkeypatch, tmp_path):
    import api_server
    import job_admission
    cp.post("/api/v2/auth/signup", json={"email": "map@example.com", "password": "hunter22222", "name": "Map User"})
    aid = cp.get("/api/v2/auth/me", headers=ADMIN).json()["id"]
    path = str(tmp_path / "ledger.db")
    db = MigrationDB(path)
    bulk_seed_identities(db, [("a@s.com", "a@t.com"), ("b@s.com", "b@t.com")])
    db.set_identity_status("a@s.com", "DONE")
    monkeypatch.setattr(api_server, "_ledger_path", lambda _aid: path)
    monkeypatch.setattr(job_admission, "list_active", lambda: [])
    return aid, path


def _rows(path):
    with sqlite3.connect(path) as c:
        return {s: (t, st) for s, t, st in c.execute("SELECT source_email, target_email, status FROM identity_map")}


def test_the_map_is_read_and_hand_edits_are_saved(cp, monkeypatch, tmp_path):  # noqa: F811
    aid, path = _setup(cp, monkeypatch, tmp_path)
    got = cp.get(f"/api/v2/identities/map?account_id={aid}", headers=ADMIN).json()["rows"]
    assert [r["source_email"] for r in got] == ["a@s.com", "b@s.com"]

    r = cp.post("/api/v2/identities/map", headers=ADMIN, json={**REASON, "account_id": aid, "pairs": [
        {"source": "a@s.com", "target": "boss@t.com"},       # moved: back to PENDING
        {"source": "b@s.com", "target": ""},                 # unwired: not migrated
        {"source": "C@s.com", "target": "c@t.com"}]})        # new
    assert r.json()["ok"] is True, r.text
    assert _rows(path) == {"a@s.com": ("boss@t.com", "PENDING"), "c@s.com": ("c@t.com", "PENDING")}


def test_an_edit_is_refused_while_a_job_runs_or_for_a_non_address(cp, monkeypatch, tmp_path):  # noqa: F811
    aid, path = _setup(cp, monkeypatch, tmp_path)
    bad = cp.post("/api/v2/identities/map", headers=ADMIN, json={
        **REASON, "account_id": aid, "pairs": [{"source": "a@s.com", "target": "nobody"}]})
    assert bad.json()["ok"] is False

    import job_admission
    monkeypatch.setattr(job_admission, "list_active", lambda: [{"account_id": aid}])
    busy = cp.post("/api/v2/identities/map", headers=ADMIN, json={
        **REASON, "account_id": aid, "pairs": [{"source": "a@s.com", "target": "z@t.com"}]})
    assert busy.json()["ok"] is False and "running" in busy.text
    assert _rows(path)["a@s.com"] == ("a@t.com", "DONE")
