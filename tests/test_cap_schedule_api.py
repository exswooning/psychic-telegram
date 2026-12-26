"""The API half of cap_schedule: the plan endpoint, the minute loop's start/stop, and a start the API refuses."""
import asyncio
import json
import types
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

import api_server as A
import cap_schedule as C
import run_watch
from db import MigrationDB, bulk_seed_identities

USERS = ["u1@a.test", "u2@a.test", "u3@a.test"]


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = str(tmp_path / "ledger.db")
    d = MigrationDB(path)
    bulk_seed_identities(d, [(u, u.replace("@a.", "@b.")) for u in USERS])
    d.conn.executemany("INSERT INTO discovery(source_user, scanned_at, total_bytes) VALUES (?,?,?)",
                       [(u, "2026-12-02T00:00:00Z", 300 * 1024 ** 3) for u in USERS])
    d.conn.commit()
    d.close()
    monkeypatch.setattr(A, "_account_db_path", lambda aid: path)
    monkeypatch.setattr(A, "_resolve_account", lambda body, op: 7)
    monkeypatch.setattr(A.accounts_auth, "list_accounts", lambda: [{"id": 7}])

    async def gated(op, action, body, target, fn, **kw):
        ok, detail = fn()
        return {"ok": ok, "detail": detail}
    monkeypatch.setattr(A, "_gated", gated)
    return path


def _post(**kw):
    body = A.CapScheduleAction(reason="test run", account_id=7, **kw)
    return asyncio.run(A.cap_schedule_run(body, A.Operator(name="t", role="admin", account_id=7, is_superadmin=True)))


def _view(path):
    d = MigrationDB(path)
    try:
        return C.view(d)
    finally:
        d.close()


def test_plan_cuts_the_users_still_not_done_into_batches_by_size(ledger):
    out = _post(action="plan", daily_gb=700, user_workers=24)
    assert out["ok"] and "2 batch(es) for 3 users, 3 sized by the source scan" in out["detail"]      # 300 + 300 fit under 700; a third does not
    v = _view(ledger)
    assert sorted(b["users"] for b in v["batches"]) == [1, 2]
    assert v["options"]["user_workers"] == 24 and v["paused"] is False
    assert _post(action="pause")["ok"] and _view(ledger)["paused"] is True
    assert _post(action="resume")["ok"] and _view(ledger)["paused"] is False
    assert _post(action="clear")["detail"].startswith("2 batch(es)")


def test_a_plan_made_straight_after_a_heavy_day_waits_for_the_window(ledger):
    d = MigrationDB(ledger)
    d.conn.execute("INSERT INTO upload_ledger(target_user, day_utc, bytes_sent) VALUES (?,?,?)",
                   ("u1@b.test", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H"), 800 * 1024 ** 3))
    d.conn.commit()
    d.close()
    out = _post(action="plan", daily_gb=700)
    assert "already used the allowance" in out["detail"] and _view(ledger)["wakeAt"]
    assert _post(action="plan", daily_gb=700, wait_for_window=False)["ok"]                        # an operator may override


def test_nothing_to_plan_when_every_user_is_done(ledger):
    d = MigrationDB(ledger)
    for u in USERS:
        d.set_identity_status(u, "DONE", "")
    d.close()
    assert _post(action="plan")["ok"] is False


def test_the_loop_starts_a_due_batch_and_records_the_pid(ledger, monkeypatch):
    _post(action="plan", daily_gb=700, user_workers=24, wait_for_window=False)
    monkeypatch.setattr(A, "_account_jobs", lambda aid: [])
    import job_queue
    monkeypatch.setattr(job_queue, "waiting", lambda aid=None: [])
    todo = A._cap_schedule_ticks()
    assert len(todo) == 1
    aid, path, batch, opts = todo[0]
    seen = {}

    async def fake_start(body, op):
        seen["body"], seen["op"] = body, op
        return types.SimpleNamespace(body=b'{"ok":true,"detail":"started pid 777: main.py --account-id 7"}')
    monkeypatch.setattr(A, "migrate_start", fake_start)
    asyncio.run(A._cap_start_batch(aid, path, batch, opts))
    assert seen["body"].services == ["drive"] and seen["body"].dms_after is False and seen["body"].user_workers == 24
    assert seen["body"].users == json.loads(batch["users"]) and seen["op"].is_superadmin
    d = MigrationDB(ledger)
    try:
        assert tuple(d.conn.execute("SELECT pid, status FROM cap_batches WHERE id=?", (batch["id"],)).fetchone()) == (777, "RUNNING")
    finally:
        d.close()


def test_a_start_the_api_refuses_is_noted_and_tried_later(ledger, monkeypatch):
    _post(action="plan", daily_gb=700, wait_for_window=False)
    monkeypatch.setattr(A, "_account_jobs", lambda aid: [])
    import job_queue
    monkeypatch.setattr(job_queue, "waiting", lambda aid=None: [])
    aid, path, batch, opts = A._cap_schedule_ticks()[0]

    async def refuse(body, op):
        raise HTTPException(409, "another job is running")
    monkeypatch.setattr(A, "migrate_start", refuse)
    asyncio.run(A._cap_start_batch(aid, path, batch, opts))
    v = _view(ledger)
    assert v["wakeAt"] and v["batches"][0]["status"] == "PENDING" and "409" in v["batches"][0]["note"]


def test_the_loop_stops_a_run_at_the_limit_and_the_stop_reads_as_a_stop(ledger, monkeypatch):
    _post(action="plan", daily_gb=700, wait_for_window=False)
    live = []
    monkeypatch.setattr(A, "_account_jobs", lambda aid: live)
    import job_queue
    monkeypatch.setattr(job_queue, "waiting", lambda aid=None: [])
    assert len(A._cap_schedule_ticks()) == 1                          # starts the batch: RUNNING
    d = MigrationDB(ledger)
    for i in range(C.STORM_FAILS + 1):
        d.log_audit(USERS[0], f"f{i}", "file", "FAILED", "HTTP 403 (userRateLimitExceeded)")
    d.close()
    live.append({"job_name": "migrate", "pid": 4242})
    signals = []
    monkeypatch.setattr(A, "_cap_signal", lambda *a: signals.append(a))
    assert A._cap_schedule_ticks() == []                              # nothing to start: it stops instead
    assert signals and signals[0][:3] == (7, 4242, False) and "daily limit" in signals[0][3]
    assert "cap-schedule.stop" in run_watch.STOP_ACTIONS and "cap-schedule.force-stop" in run_watch.STOP_ACTIONS


def test_the_loop_starts_sleep_work_as_contacts_and_tasks_with_gmail_settings_and_no_dms(ledger, monkeypatch):
    d = MigrationDB(ledger)
    d.set_identity_status("u1@a.test", "DONE", "")
    d.mark_services_done("u1@a.test", {"drive"})
    d.close()
    out = _post(action="plan", daily_gb=700, sleep_services=["contacts", "tasks"])
    assert out["ok"] and "first batch starts" not in out["detail"]
    d = MigrationDB(ledger)
    C.set_first_wake(d, datetime.now(timezone.utc) + timedelta(hours=5))               # sleeping at the limit
    d.close()
    monkeypatch.setattr(A, "_account_jobs", lambda aid: [])
    import job_queue
    monkeypatch.setattr(job_queue, "waiting", lambda aid=None: [])
    (aid, path, batch, opts), = A._cap_schedule_ticks()
    assert batch["name"] == "sleep-work"
    seen = {}

    async def fake_start(body, op):
        seen["body"] = body
        return types.SimpleNamespace(body=b'{"ok":true,"detail":"started pid 55: main.py"}')
    monkeypatch.setattr(A, "migrate_start", fake_start)
    asyncio.run(A._cap_start_batch(aid, path, batch, opts))
    b = seen["body"]
    assert b.services == ["contacts", "tasks"] and b.mail_mode == "dms" and b.dms_after is False and b.users == ["u1@a.test"]
    assert "while Drive sleeps" in b.reason


def test_a_waiting_deploy_reaches_the_scheduler_so_no_batch_starts(ledger, monkeypatch):
    _post(action="plan", daily_gb=700, wait_for_window=False)
    monkeypatch.setattr(A, "_account_jobs", lambda aid: [])
    import job_queue
    import verification_repairs
    monkeypatch.setattr(job_queue, "waiting", lambda aid=None: [])
    monkeypatch.setattr(verification_repairs, "deploy_pending", lambda: True)
    assert A._cap_schedule_ticks() == []
    monkeypatch.setattr(verification_repairs, "deploy_pending", lambda: False)
    assert len(A._cap_schedule_ticks()) == 1


def test_the_loop_starts_the_link_rewrite_for_delivered_mailboxes_complete_only(ledger, monkeypatch):
    d = MigrationDB(ledger)
    with d.write() as c:
        c.execute("CREATE TABLE IF NOT EXISTS mail_count_checks (checked_at TEXT NOT NULL, report TEXT NOT NULL)")
        c.execute("INSERT INTO mail_count_checks VALUES (?,?)", ("2026-12-01T00:00:00Z", __import__("json").dumps(
            {"users": [{"source": "u1@a.test", "verdict": "COUNTS_MATCH"}]})))
    d.close()
    _post(action="plan", daily_gb=700, sleep_services=["link_rewrite"])
    d = MigrationDB(ledger)
    C.set_first_wake(d, datetime.now(timezone.utc) + timedelta(hours=5))
    d.close()
    monkeypatch.setattr(A, "_account_jobs", lambda aid: [])
    import job_queue
    monkeypatch.setattr(job_queue, "waiting", lambda aid=None: [])
    (aid, path, batch, opts), = A._cap_schedule_ticks()
    seen = {}
    monkeypatch.setattr(A, "_run_admitted", lambda argv, a, name, **kw: seen.update(argv=argv, name=name) or (True, "started pid 66: x"))
    asyncio.run(A._cap_start_batch(aid, path, batch, opts))
    assert seen["name"] == "link-rewrite" and "--complete-only" in seen["argv"] and "--apply" in seen["argv"]
    assert seen["argv"][seen["argv"].index("--user") + 1] == "u1@a.test" and str(aid) in seen["argv"]
    d = MigrationDB(ledger)
    assert d.conn.execute("SELECT pid FROM cap_batches WHERE id=?", (batch["id"],)).fetchone()[0] == 66
    d.close()
