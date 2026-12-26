"""The parity gate on the API: the migration page reads one verdict, computed from the ledger."""
import pytest

pytest.importorskip("httpx2", reason="starlette TestClient needs httpx2")
from tests.test_one_to_one_api import _row, _signup, _users, cp  # noqa: E402,F401 - fixture

import parity_gate  # noqa: E402


def test_it_needs_a_login(cp):  # noqa: F811
    assert cp.get("/api/v2/parity-gate").status_code in (401, 403)


def test_a_migration_whose_users_were_all_checked_identical_reads_parity(cp):  # noqa: F811
    aid = _signup(cp)
    _users(cp.ledger, "ann", "bob")
    for u in ("ann", "bob"):
        for s in parity_gate.SERVICES:
            _row(cp.ledger, u, s, "IDENTICAL")
    v = cp.get("/api/v2/parity-gate", params={"account_id": aid}).json()
    assert v["verdict"] == "PARITY" and v["usersAtParity"] == 2 and v["differenceKinds"] == []


def test_differences_come_back_grouped_by_kind_with_who_acts(cp):  # noqa: F811
    aid = _signup(cp)
    _users(cp.ledger, "ann")
    for s in parity_gate.SERVICES:
        _row(cp.ledger, "ann", s, "DIFFERENCES" if s == "drive" else "IDENTICAL")
    v = cp.get("/api/v2/parity-gate", params={"account_id": aid}).json()
    assert v["verdict"] == "NOT_PARITY"
    assert v["differenceKinds"] and v["differenceKinds"][0]["users"] == ["ann@a.com"]


def test_the_dms_can_be_run_again_with_a_reason_and_is_audited(cp, monkeypatch):  # noqa: F811
    import api_server
    aid = _signup(cp)
    seen = []
    monkeypatch.setattr(api_server, "_start_dms",
                        lambda a, require_clean, why, fresh=False, check_only=False, **_: seen.append((a, require_clean, why, check_only)) or (True, "started pid 7"))
    r = cp.post("/api/v2/dms/start", json={"reason": "cutover final mail", "account_id": aid})
    assert r.status_code == 200 and r.json()["ok"], r.text
    assert seen and seen[0][0] == aid and seen[0][1] is False and "cutover final mail" in seen[0][2]
    assert cp.post("/api/v2/dms/start", json={"account_id": aid}).status_code == 422, "a reason is required"


def test_every_check_re_saves_the_gate_verdict():
    """Saved only after the import's check, infinex's verdict read 1 of 3 at parity while a later full check had made
    it 2 of 3 (26 Dec 2026), and a gate incident would stay open after a repair's re-check fixed the last difference
    (lesson 131). Every verify job now ends by recording the gate, once."""
    import api_server as api
    assert api._job_follow_ons("verify", ["verify_sample.py"], None) == ["parity-gate"]
    assert api._job_follow_ons("verify", ["verify_sample.py"], ["parity-gate"]) == ["parity-gate"]
    assert api._job_follow_ons("verify", ["verify_sample.py"], "repair") == ["repair", "parity-gate"]
    assert api._job_follow_ons("migrate", ["main.py"], None) == []
