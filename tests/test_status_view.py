"""status_view: where a migration stands, in plain words, from the ledger alone. Every number a count of rows, the chart's
points real timestamps, no dates for what has not happened, and nothing about HOW the work is done unless asked for."""
import asyncio
import json

import pytest

import api_server as A
import status_view as S
from db import MigrationDB, bulk_seed_identities

USERS = [f"u{i}@a.test" for i in range(1, 6)]


@pytest.fixture
def sdb(tmp_path):
    d = MigrationDB(str(tmp_path / "ledger.db"))
    bulk_seed_identities(d, [(u, u.replace("@a.", "@b.")) for u in USERS])
    for u in USERS[:2]:
        d.set_identity_status(u, "DONE", "")
        d.mark_services_done(u, {"drive", "contacts", "tasks"})
    d.set_identity_status(USERS[2], "RUNNING", "")
    d.set_identity_status(USERS[3], "FAILED", "acceptance: failed -- open findings: 3 A source file has no copy")
    d.conn.executemany(
        "INSERT INTO id_mapping(source_user, source_id, target_id, type, created_at) VALUES (?,?,?,?,?)",
        [("u1@a.test", "f1", "t1", "file", "2026-12-01T10:05:00Z"), ("u1@a.test", "d1", "t2", "folder", "2026-12-01T10:40:00Z"),
         ("u2@a.test", "f2", "t3", "file", "2026-12-02T09:00:00Z"), ("u3@a.test", "f3", "t4", "file", "2026-12-02T11:00:00Z")])
    d.conn.commit()
    yield d
    d.close()


def test_the_counts_and_headline_are_the_ledgers_own(sdb):
    out = S.build(sdb)
    assert out["accounts"] == {"total": 5, "moved": 2, "running": 1, "secondPass": 1, "waiting": 1}
    assert out["counts"] == {"files": 3, "folders": 1, "emails": 0}
    assert out["headline"]["state"] == "on_track"                      # one is still running
    assert [a["user"] for a in out["attention"]] == ["u4"] and out["attention"][0]["note"] == "Some files still need migrating"
    by = {r["user"]: r for r in out["accountList"]}
    assert by["u1"]["status"] == "Migrated" and by["u3"]["note"] == "Being migrated now" and by["u5"]["status"] == "Waiting"


def test_with_no_job_running_nobody_is_being_migrated_now(sdb):
    """A run that died leaves its people RUNNING: an approved migration read '2 being migrated now' weeks later (28 Dec 2026)."""
    out = S.build(sdb, active=False)
    assert out["accounts"] == {"total": 5, "moved": 2, "running": 0, "secondPass": 1, "waiting": 2}
    assert out["headline"]["state"] == "attention"
    u3 = next(r for r in out["accountList"] if r["user"] == "u3")
    assert u3["status"] == "Waiting" and u3["note"] != "Being migrated now"


def test_progress_counts_a_user_when_their_last_file_landed_not_when_a_later_pass_touched_them(sdb):
    pts = S.build(sdb)["progress"]
    assert pts == [{"at": "2026-12-01T10:00:00Z", "done": 1}, {"at": "2026-12-02T09:00:00Z", "done": 2}]   # u3 is not DONE


def test_stages_say_how_far_each_part_is_and_never_guess_a_date(sdb):
    st = {s["key"]: s for s in S.build(sdb)["stages"]}
    assert (st["files"]["done"], st["files"]["total"], st["files"]["state"]) == (2, 5, "active")
    assert st["extras"]["state"] == "next" and "calendar 0 of 5" in st["extras"]["detail"]           # no calendar yet
    assert st["mail"]["detail"] == "Not counted yet" and st["checks"]["state"] == "next"
    assert st["signoff"]["state"] == "next"
    blob = json.dumps(S.build(sdb)).lower()
    assert not any(w in blob for w in ("\"eta\"", "estimate", "expected", "finish by", "will finish"))


def test_mail_and_checks_come_from_their_own_records(sdb):
    sdb.conn.execute("CREATE TABLE IF NOT EXISTS mail_count_checks (checked_at TEXT NOT NULL, report TEXT NOT NULL)")
    sdb.conn.execute("INSERT INTO mail_count_checks VALUES (?,?)", ("2026-12-04T00:00:00Z", json.dumps({"users": [
        {"source": "u1@a.test", "verdict": "COUNTS_MATCH", "targetMessages": 10},
        {"source": "u2@a.test", "verdict": "SOURCE_DUPLICATES", "targetMessages": 5},
        {"source": "u3@a.test", "verdict": "TARGET_SHORT", "targetMessages": 1}]})))
    for u, svc, verdict in (("u1@a.test", "drive", "IDENTICAL"), ("u1@a.test", "gmail", "EMPTY"), ("u2@a.test", "drive", "DIFFERENCES")):
        sdb.conn.execute("INSERT INTO user_verification(source_user, service, verified_at, verdict, payload) VALUES (?,?,?,?,?)",
                         (u, svc, "2026-12-05T00:00:00Z", verdict, "{}"))
    sdb.conn.commit()
    out = S.build(sdb)
    st = {s["key"]: s for s in out["stages"]}
    assert (st["mail"]["done"], st["mail"]["total"]) == (2, 5) and out["counts"]["emails"] == 15
    assert (st["checks"]["done"], st["checks"]["total"]) == (1, 5)                 # u2 has a difference


def test_all_moved_and_approved_headlines(sdb):
    for u in USERS:
        sdb.set_identity_status(u, "DONE", "")
        sdb.mark_services_done(u, {"drive", "contacts", "tasks", "calendar"})
    sdb.conn.execute("CREATE TABLE IF NOT EXISTS mail_count_checks (checked_at TEXT NOT NULL, report TEXT NOT NULL)")
    sdb.conn.execute("INSERT INTO mail_count_checks VALUES (?,?)", ("2026-12-04T00:00:00Z", json.dumps(
        {"users": [{"source": u, "verdict": "COUNTS_MATCH", "targetMessages": 1} for u in USERS]})))
    for u in USERS:
        sdb.conn.execute("INSERT INTO user_verification(source_user, service, verified_at, verdict, payload) VALUES (?,?,?,?,?)",
                         (u, "drive", "2026-12-05T00:00:00Z", "IDENTICAL", "{}"))
    sdb.conn.commit()
    assert S.build(sdb)["headline"]["state"] == "all_moved"
    assert S.build(sdb, approved_at="2026-12-09T00:00:00Z")["headline"]["state"] == "approved"


def test_a_failure_in_the_ledger_never_reaches_the_page_as_technical_text(sdb):
    blob = json.dumps(S.build(sdb))
    assert "acceptance" not in blob and "findings" not in blob
    assert S.plain_note("drive: no access; acceptance: failed", "FAILED") == "The new account was not ready; it is retried in the final pass"
    assert S.plain_note("anything", "BLOCKED") == "Waiting on something outside the migration"


def test_activity_names_only_the_plain_kinds_of_run():
    runs = [{"jobName": "migrate", "startedAt": "2026-12-06T09:43:00Z", "finishedAt": None, "rc": None, "running": True},
            {"jobName": "seed", "startedAt": "x", "finishedAt": "y", "rc": 0, "running": False},
            {"jobName": "dms", "startedAt": "a", "finishedAt": "2026-12-05T00:00:00Z", "rc": 0, "running": False},
            {"jobName": "migrate", "startedAt": "a", "finishedAt": "2026-12-04T00:00:00Z", "rc": -2, "running": False}]
    assert [a["text"] for a in S._activity(runs)] == ["Files and data transfer is running", "Email transfer finished",
                                                      "Files and data transfer was paused"]


def test_only_a_superadmin_gets_the_operator_panel(sdb, monkeypatch):
    monkeypatch.setattr(A, "_require_account_access", lambda aid, op: None)
    monkeypatch.setattr(A, "_account_db_path", lambda aid: sdb.path if hasattr(sdb, "path") else sdb.db_path)
    monkeypatch.setattr(A, "_account_jobs", lambda aid: [{"job_name": "migrate", "pid": 9, "started_at": "t"}])
    monkeypatch.setattr(A.accounts_auth, "get_tenant_config", lambda aid, side: {"domain": f"{side}.test"})
    import lifecycle
    import run_watch
    monkeypatch.setattr(lifecycle, "state", lambda aid: {})
    monkeypatch.setattr(run_watch, "list_runs", lambda aid, limit=60: [])
    monkeypatch.setattr(run_watch, "list_incidents", lambda st=None, account_id=None, limit=100:
                        [{"id": 7, "kind": "x", "title": "T", "severity": "warn", "status": st}] if st == "open" else [])
    client = A.Operator(name="client", role="viewer", account_id=5)
    boss = A.Operator(name="boss", role="admin", account_id=5, is_superadmin=True)
    plain = asyncio.run(A.migration_status(5, client))
    full = asyncio.run(A.migration_status(5, boss))
    assert "internal" not in plain and plain["source"] == "source.test"
    assert full["internal"]["jobs"][0]["pid"] == 9 and full["internal"]["incidents"][0]["id"] == 7
    assert full["internal"]["capSchedule"]["batches"] == []
    assert full["accounts"]["running"] == 1
    monkeypatch.setattr(A, "_account_jobs", lambda aid: [])
    assert asyncio.run(A.migration_status(5, client))["accounts"]["running"] == 0


def test_a_finished_account_with_file_records_counts_as_moved_even_with_no_service_note(sdb):
    """55 finished accounts on a. -> b. had no 'drive' in their service list: the page read 233 of 300 beside 288 moved."""
    sdb.set_identity_status("u3@a.test", "DONE", "")             # no mark_services_done: an old ledger
    st = {s["key"]: s for s in S.build(sdb)["stages"]}
    assert st["files"]["done"] == 3                              # u1, u2 by their note; u3 by its file record


def test_each_accounts_newest_mail_check_wins_across_every_report(sdb):
    sdb.conn.execute("CREATE TABLE IF NOT EXISTS mail_count_checks (checked_at TEXT NOT NULL, report TEXT NOT NULL)")
    sdb.conn.execute("INSERT INTO mail_count_checks VALUES (?,?)", ("2026-12-04T00:00:00Z", json.dumps({"users": [
        {"source": u, "verdict": "COUNTS_MATCH", "targetMessages": 2} for u in USERS]})))
    sdb.conn.execute("INSERT INTO mail_count_checks VALUES (?,?)", ("2026-12-05T00:00:00Z", json.dumps({"users": [   # a small later check
        {"source": "u1@a.test", "verdict": "TARGET_SHORT", "targetMessages": 1}]})))
    sdb.conn.commit()
    out = S.build(sdb)
    st = {s["key"]: s for s in out["stages"]}
    assert (st["mail"]["done"], st["mail"]["total"]) == (4, 5) and out["counts"]["emails"] == 8


def test_a_complete_identical_check_counts_a_mailbox_with_a_stale_count_as_moved(sdb):
    # a. -> b., 13 Dec 2026: "Email 295 of 300" from 5 stale count verdicts while all 5 mailboxes were identical.
    sdb.conn.execute("CREATE TABLE IF NOT EXISTS mail_count_checks (checked_at TEXT NOT NULL, report TEXT NOT NULL)")
    sdb.conn.execute("INSERT INTO mail_count_checks VALUES (?,?)", ("2026-12-04T00:00:00Z", json.dumps(
        {"users": [{"source": "u1@a.test", "verdict": "TARGET_SHORT", "targetMessages": 9}]})))
    sdb.conn.execute("INSERT INTO user_verification(source_user, service, verified_at, verdict, payload) VALUES (?,?,?,?,?)",
                     ("u1@a.test", "gmail", "2026-12-05T00:00:00Z", "IDENTICAL", "{}"))
    sdb.conn.commit()
    assert {s["key"]: s for s in S.build(sdb)["stages"]}["mail"]["done"] == 1


def test_the_check_stage_and_each_account_come_from_the_parity_gate(sdb):
    gate = {"verdict": "NOT_PARITY", "users": 5, "usersAtParity": 4, "asOf": "2026-12-13T09:42:30Z",
            "perUser": {u: ("NOT_PARITY" if u == "u2@a.test" else "PARITY") for u in USERS},
            "accepted": [{"kind": "calendar.cancelled_on_source"}] * 3, "unverified": [],
            "differences": [{"user": "u2@a.test", "kind": "drive.native_structure", "how": "person"}] * 2}
    out = S.build(sdb, gate=gate)
    st = {s["key"]: s for s in out["stages"]}["checks"]
    assert (st["title"], st["done"], st["total"]) == ("One-to-one check", 4, 5) and "3 difference(s) you accepted" in st["detail"]
    left = out["check"]["left"]
    assert left[0]["accounts"] == ["u2"] and left[0]["items"] == 2 and left[0]["who"] == "Needs you"
    assert left[0]["title"] != "drive.native_structure"                       # the plain title, not the id
    by = {r["user"]: r for r in out["accountList"]}
    assert by["u1"]["check"] == "Matches" and by["u2"]["check"] == "Needs a look" and by["u2"]["checkNote"] == left[0]["title"]


def test_an_empty_ledger_is_not_on_track(tmp_path):
    d = MigrationDB(str(tmp_path / "empty.db"))
    try:
        assert S.build(d)["headline"]["state"] == "empty"
    finally:
        d.close()

