"""A run or a catch-up set for a time starts then, through the same endpoint a click uses; a missed time is
reported, never started late; one due beside a running job of its client waits for it (lesson 197)."""
import asyncio
import sqlite3

import pytest
from fastapi.responses import JSONResponse

import control_plane_db as cpdb
import scheduled_runs as sr


@pytest.fixture
def cp(tmp_path, monkeypatch):
    path = str(tmp_path / "cp.db")
    monkeypatch.setattr(cpdb, "_db_path", lambda: path)
    cpdb.apply_migrations(path)
    return path


def _set(cp, run_id, run_at, column="run_at"):
    c = sqlite3.connect(cp); c.execute(f"UPDATE scheduled_runs SET {column}=? WHERE id=?", (run_at, run_id)); c.commit(); c.close()


def test_time_needs_a_zone_and_is_stored_utc():
    assert sr.to_utc_iso("2026-11-03T02:00:00+05:45") == "2026-11-02T20:15:00Z"
    assert sr.to_utc_iso("2026-11-03T02:00:00Z") == "2026-11-03T02:00:00Z"
    with pytest.raises(ValueError):
        sr.to_utc_iso("2026-11-03T02:00:00")


def test_a_chosen_time_is_at_least_a_minute_from_now():
    assert sr.chosen_time(sr.now_iso(120)) > sr.now_iso(60)
    with pytest.raises(ValueError, match="at least a minute from now"):
        sr.chosen_time(sr.now_iso(30))


def test_a_due_run_waits_for_its_clients_running_job(cp):
    rid = sr.add(3, sr.now_iso(-sr.GRACE_SEC + 5), {"kind": "delta"}, "op")      # a poll before it would be missed
    assert sr.claim_due({3}) == ([], 0)
    row = sr.listing(3)[0]
    assert (row["status"], row["kind"]) == ("PENDING", "delta") and row["runAt"] >= sr.now_iso(-5)
    assert "when the running job ends" in row["detail"]
    assert [r["id"] for r in sr.claim_due({4})[0]] == [rid]                      # only its own client's job holds it


def test_approval_cancels_what_was_set_before_it_and_not_what_is_set_after(cp):
    import lifecycle
    before, other = sr.add(3, sr.now_iso(-5), {}, "op"), sr.add(4, sr.now_iso(3600), {}, "op")
    _set(cp, before, sr.now_iso(-3600), "created_at")
    lifecycle.approve(3, "boss")
    after = sr.add(3, sr.now_iso(3600), {}, "op")
    _set(cp, after, sr.now_iso(5), "created_at")
    assert sr.claim_due() == ([], 0)
    assert {r["id"]: (r["status"], r["detail"]) for r in sr.listing()} == {
        before: ("CANCELLED", "the migration was approved"), after: ("PENDING", ""), other: ("PENDING", "")}


def test_only_a_due_run_is_claimed_and_only_once(cp):
    soon = sr.add(3, sr.now_iso(3600), {"services": ["all"]}, "op")
    due = sr.add(3, sr.now_iso(-5), {"services": ["drive"]}, "op")
    runs, missed = sr.claim_due()
    assert [r["id"] for r in runs] == [due] and missed == 0
    assert runs[0]["payload"] == {"services": ["drive"]}
    assert sr.claim_due() == ([], 0)                      # claimed: never started twice
    assert [r["status"] for r in sr.listing(3) if r["id"] == soon] == ["PENDING"]


def test_a_run_missed_while_the_api_was_down_is_not_started_late(cp):
    rid = sr.add(3, sr.now_iso(-5), {}, "op")
    _set(cp, rid, sr.now_iso(-sr.GRACE_SEC - 60))
    assert sr.claim_due() == ([], 1)
    assert sr.listing(3)[0]["status"] == "MISSED"


def test_cancel_only_a_pending_run_of_that_account(cp):
    rid = sr.add(3, sr.now_iso(3600), {}, "op")
    assert not sr.cancel(rid, 4)
    assert sr.cancel(rid, 3) and not sr.cancel(rid, 3)
    assert sr.listing(3)[0]["status"] == "CANCELLED"


def test_the_loop_starts_a_due_run_through_migrate_start(cp, monkeypatch):
    import api_server
    seen = []

    async def fake_start(body, op):
        seen.append((body.services, body.reason, op.account_id))
        return JSONResponse({"ok": True, "detail": "started pid 7"})
    monkeypatch.setattr(api_server, "migrate_start", fake_start)
    rid = sr.add(3, sr.now_iso(-5), {"services": ["drive"], "reason": "night run", "account_id": 3}, "op")
    asyncio.run(api_server._start_due_runs())
    assert seen == [(["drive"], "night run", 3)]
    row = sr.listing(3)[0]
    assert (row["id"], row["status"], row["detail"]) == (rid, "STARTED", "started pid 7")


def test_a_catch_up_goes_to_the_delta_endpoint_and_its_refusal_is_not_a_start(cp, monkeypatch):
    import api_server
    seen = []

    async def refuse(body, op):
        seen.append((body.catch_up, body.days, body.account_id, op.name))
        return JSONResponse({"ok": False, "detail": "Not started: a delta is already running for this account"})
    monkeypatch.setattr(api_server, "migrate_delta", refuse)
    sr.add(3, sr.now_iso(-5), {"kind": "delta", "reason": "once", "catch_up": True, "account_id": 3}, "op")
    asyncio.run(api_server._start_due_runs())
    assert seen == [(True, None, 3, "scheduled by op")]
    row = sr.listing(3)[0]
    assert row["status"] == "FAILED" and row["detail"].startswith("Not started: a delta")


def test_a_refused_start_is_recorded_not_lost(cp, monkeypatch):
    import api_server
    from fastapi import HTTPException

    async def refuse(body, op):
        raise HTTPException(409, "Not started: target is full")
    monkeypatch.setattr(api_server, "migrate_start", refuse)
    sr.add(3, sr.now_iso(-5), {"services": ["all"], "reason": "night run", "account_id": 3}, "op")
    asyncio.run(api_server._start_due_runs())
    row = sr.listing(3)[0]
    assert row["status"] == "FAILED" and "target is full" in row["detail"]
