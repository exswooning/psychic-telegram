"""cap_schedule: Drive in batches under Google's daily copy limit (a. -> b., Dec 2026), decided by Bitport.
tick() only decides; these tests drive it with a clock and fake live jobs through the cycle a script ran by hand."""
from datetime import datetime, timedelta, timezone

import json

import pytest

import cap_schedule as C
from db import MigrationDB, bulk_seed_identities

JOB = {"job_name": "migrate", "pid": 4242}
USERS = ["u1@a.test", "u2@a.test", "u3@a.test"]


@pytest.fixture
def sdb(tmp_path):
    d = MigrationDB(str(tmp_path / "ledger.db"))
    bulk_seed_identities(d, [(u, u.replace("@a.", "@b.")) for u in USERS])
    C.ensure_tables(d)
    yield d
    d.close()


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def _plan(d, *batches):
    C.save_plan(d, [list(b) for b in batches], {u: 10 for u in USERS})


def _refuse(d, n):
    for i in range(n):
        d.log_audit(USERS[0], f"f{i}", "file", "FAILED", "exhausted 9 retries on HTTP 403 (userRateLimitExceeded)")


def test_users_are_packed_into_batches_under_the_budget():
    batches = C.plan_batches({"a": 60, "b": 50, "c": 40, "d": 30, "big": 500}, budget=100)
    assert sorted(map(sorted, batches)) == [["a", "c"], ["b", "d"], ["big"]]      # first fit, biggest first
    assert C.plan_batches({}, 100) == []


def test_wake_when_the_first_burst_of_copies_has_aged_out():
    now = _now()
    burst = [now - timedelta(hours=10, minutes=m) for m in range(0, 20, 5)]          # one burst, 10 h ago
    later = [now - timedelta(hours=2)]                                              # a second one, 2 h ago
    got = C.wake_time(burst + later, now)
    assert got == max(burst) + C.WINDOW_MARGIN                                       # the first burst, not the later one
    assert C.wake_time([], now) == now + timedelta(hours=1)
    assert C.wake_time([now - timedelta(hours=23, minutes=58)], now) == now + C.MIN_WAIT     # never retry at once


def test_sizes_come_from_the_scan_and_the_rest_get_the_median(sdb):
    sdb.conn.executemany("INSERT INTO discovery(source_user, scanned_at, total_bytes) VALUES (?,?,?)", [("u1@a.test", "2026-12-01T00:00:00Z", 5),
                                                                 ("u1@a.test", "2026-12-02T00:00:00Z", 7),
                                                                 ("u2@a.test", "2026-12-02T00:00:00Z", 9)])
    sdb.conn.commit()
    sizes, known = C.user_sizes(sdb, USERS)
    assert sizes == {"u1@a.test": 7, "u2@a.test": 9, "u3@a.test": 9} and known == 2        # newest scan; median (9) for u3


def test_a_full_day_storm_stop_sleep_and_resume(sdb):
    _plan(sdb, USERS[:2], USERS[2:])
    t0 = _now()
    act = C.tick(sdb, [], t0)
    assert act["do"] == "start" and act["batch"]["name"] == "batch-1"
    assert C.tick(sdb, [JOB], t0 + timedelta(seconds=10))["do"] == "idle"                  # copying, no refusals
    _refuse(sdb, C.STORM_FAILS + 1)
    stop = C.tick(sdb, [JOB], t0 + timedelta(seconds=30))
    assert stop["do"] == "stop" and stop["pids"] == [4242] and "daily limit" in stop["why"]
    assert C.tick(sdb, [JOB], t0 + timedelta(seconds=40))["do"] == "idle"                  # asked once, waiting
    assert C.tick(sdb, [JOB], t0 + timedelta(seconds=30 + C.FORCE_AFTER_SEC + 5))["do"] == "force_stop"
    gone = C.tick(sdb, [], t0 + timedelta(seconds=200))
    assert gone["do"] == "idle" and "sleeping until" in gone["why"]
    wake = C._get(sdb, "wake_at")
    assert wake and C.parse(wake) > t0 + timedelta(minutes=14)
    assert C.view(sdb)["batches"][0]["status"] == "PENDING" and "daily limit" in C.view(sdb)["batches"][0]["note"]
    assert C.tick(sdb, [], C.parse(wake) - timedelta(seconds=30))["do"] == "idle"          # still asleep
    again = C.tick(sdb, [], C.parse(wake) + timedelta(seconds=30))
    assert again["do"] == "start" and again["batch"]["name"] == "batch-1"                  # same batch, a day on


def test_a_run_that_ends_with_users_left_is_tried_again_then_left_for_the_final_run(sdb):
    _plan(sdb, USERS)
    t = _now()
    for attempt in range(1, C.MAX_TRIES + 1):
        assert C.tick(sdb, [], t)["do"] == "start"
        t += timedelta(seconds=C.STARTUP_GRACE_SEC + 60)
        idle = C.tick(sdb, [], t)                                    # the run ended, nobody is DONE
        if attempt < C.MAX_TRIES:
            assert "sleeping until" in idle["why"] and C.view(sdb)["batches"][0]["tries"] == attempt
            t += timedelta(seconds=C.RETRY_SEC + 5)
    b = C.view(sdb)["batches"][0]
    assert b["status"] == "DONE" and "left for the final full run" in b["note"] and b["tries"] == C.MAX_TRIES


def test_a_finished_batch_hands_over_to_the_next_and_the_last_one_ends_the_plan(sdb):
    _plan(sdb, USERS[:2], USERS[2:])
    t = _now()
    assert C.tick(sdb, [], t)["batch"]["name"] == "batch-1"
    for u in USERS[:2]:
        sdb.set_identity_status(u, "DONE", "")
    t += timedelta(seconds=C.STARTUP_GRACE_SEC + 1)
    assert C.tick(sdb, [], t)["batch"]["name"] == "batch-2"          # batch-1 is DONE, the next starts at once
    sdb.set_identity_status(USERS[2], "DONE", "")
    t += timedelta(seconds=C.STARTUP_GRACE_SEC + 1)
    end = C.tick(sdb, [], t)
    assert end["do"] == "idle" and "every batch" in end["why"] and C.view(sdb)["completeAt"]
    assert [b["status"] for b in C.view(sdb)["batches"]] == ["DONE", "DONE"]


def test_a_persons_stop_pauses_the_schedule_and_only_a_person_resumes_it(sdb):
    _plan(sdb, USERS)
    t = _now()
    C.tick(sdb, [], t)
    t += timedelta(seconds=C.STARTUP_GRACE_SEC + 1)
    out = C.tick(sdb, [], t, ended_by_person=lambda batch: True)
    assert out["do"] == "idle" and "paused" in out["why"] and C.view(sdb)["paused"] is True
    assert C.tick(sdb, [], t + timedelta(days=1))["do"] == "idle"                           # time does not unpause it
    C.set_paused(sdb, False)
    assert C.tick(sdb, [], t + timedelta(days=1))["do"] == "start"


def test_it_waits_for_a_run_that_is_not_its_own_or_is_still_queued(sdb):
    _plan(sdb, USERS)
    t = _now()
    assert C.tick(sdb, [{"job_name": "delta", "pid": 1}], t)["do"] == "idle"                # someone else's run
    assert C.tick(sdb, [], t, queued=True)["do"] == "idle"
    assert C.tick(sdb, [{"job_name": "verify", "pid": 2}], t)["do"] == "start"              # a verify may run beside it
    t += timedelta(seconds=10)
    assert "starting or queued" in C.tick(sdb, [], t)["why"]                                # not in the table yet
    assert C.view(sdb)["batches"][0]["tries"] == 0                                           # ...and not counted as a try


def test_a_start_the_api_refused_is_tried_again_in_ten_minutes(sdb):
    _plan(sdb, USERS)
    t = _now()
    batch = C.tick(sdb, [], t)["batch"]
    C.start_failed(sdb, batch["id"], "429 too many jobs", t)
    assert "sleeping until" in C.tick(sdb, [], t + timedelta(minutes=5))["why"]
    assert C.tick(sdb, [], t + timedelta(minutes=11))["do"] == "start"


def test_a_ledger_with_no_plan_is_left_alone(tmp_path):
    path = str(tmp_path / "x.db")
    d = MigrationDB(path)
    assert C.has_plan(path) is False                       # no table written to a ledger that never had a plan
    _plan_ids = C.save_plan(d, [USERS], {u: 1 for u in USERS})
    d.close()
    assert C.has_plan(path) is True and _plan_ids
    d = MigrationDB(path)
    C.clear(d)
    d.close()
    assert C.has_plan(path) is False


# ---- a deploy that waits, and the work done while Drive sleeps ----------------------------------------------------------------

def _sleeping(sdb, hours=5):
    _plan(sdb, USERS)
    C.set_first_wake(sdb, _now() + timedelta(hours=hours))
    C._put(sdb, "options", json.dumps({"sleep_services": ["contacts", "tasks"]}))


def _done(sdb, user, *services):
    sdb.set_identity_status(user, "DONE", "")
    sdb.mark_services_done(user, set(services))


def test_a_waiting_deploy_holds_the_next_batch_but_not_a_runs_end(sdb):
    _plan(sdb, USERS)
    t = _now()
    assert C.tick(sdb, [], t, deploy_waiting=True)["do"] == "idle"
    assert "deploy is waiting" in C.tick(sdb, [], t, deploy_waiting=True)["why"]
    assert C.tick(sdb, [], t)["do"] == "start"                                         # the flag lifted
    t += timedelta(seconds=C.STARTUP_GRACE_SEC + 1)
    assert "deploy is waiting" in C.tick(sdb, [], t, deploy_waiting=True)["why"]       # the run ended: that is still booked ...
    assert C.view(sdb)["batches"][0]["tries"] == 1                                     # ... so the gap is real, and nothing restarted


def test_sleeping_at_the_limit_runs_contacts_and_tasks_for_finished_users_once(sdb):
    _sleeping(sdb)
    _done(sdb, USERS[0], "drive", "contacts", "tasks")        # has them already
    _done(sdb, USERS[1], "drive")                            # owed contacts and tasks
    t = _now()
    act = C.tick(sdb, [], t)
    assert act["do"] == "start" and act["batch"]["name"] == "sleep-work"
    assert json.loads(act["batch"]["users"]) == [USERS[1]] and json.loads(act["batch"]["services"]) == ["contacts", "tasks"]
    assert C.is_sleep_work(act["batch"])
    assert C.tick(sdb, [JOB], t + timedelta(seconds=30))["do"] == "idle"                # running: left alone
    sdb.mark_services_done(USERS[1], {"drive", "contacts", "tasks"})
    after = C.tick(sdb, [], t + timedelta(seconds=C.STARTUP_GRACE_SEC + 5))
    assert after["do"] == "idle" and "sleeping until" in after["why"]                     # done once: not started again this sleep
    b = [x for x in C.view(sdb)["batches"] if x["name"] == "sleep-work"][0]
    assert b["status"] == "DONE" and b["note"] == "every user finished" and b["services"] == ["contacts", "tasks"]


def test_sleep_work_is_never_retried_and_never_blocks_the_drive_batches_after_the_wake(sdb):
    _sleeping(sdb, hours=1)
    _done(sdb, USERS[0], "drive")
    t = _now()
    assert C.tick(sdb, [], t)["batch"]["name"] == "sleep-work"
    after = C.tick(sdb, [], t + timedelta(seconds=C.STARTUP_GRACE_SEC + 5))              # ended, the user still owed: not retried
    assert after["do"] == "idle"
    b = [x for x in C.view(sdb)["batches"] if x["name"] == "sleep-work"][0]
    assert b["status"] == "DONE" and "left for the final full run" in b["note"] and b["tries"] == 1
    woke = C.tick(sdb, [], C.parse(C._get(sdb, "wake_at")) + timedelta(seconds=5))
    assert woke["do"] == "start" and woke["batch"]["name"] == "batch-1"                  # the Drive batch goes on its day


def test_a_sleep_work_start_the_api_refuses_ends_the_attempt_it_does_not_queue_as_a_drive_batch(sdb):
    _sleeping(sdb)
    _done(sdb, USERS[0], "drive")
    t = _now()
    batch = C.tick(sdb, [], t)["batch"]
    C.start_failed(sdb, batch["id"], "429 too many jobs", t)
    assert [b["status"] for b in C.view(sdb)["batches"] if b["name"] == "sleep-work"] == ["DONE"]
    assert "sleeping until" in C.tick(sdb, [], t + timedelta(minutes=1))["why"]


def test_no_sleep_services_chosen_means_no_sleep_work(sdb):
    _plan(sdb, USERS)
    C.set_first_wake(sdb, _now() + timedelta(hours=5))
    _done(sdb, USERS[0], "drive")
    assert C.tick(sdb, [], _now())["do"] == "idle"


def test_a_ledger_made_before_sleep_work_gets_the_services_column(tmp_path):
    d = MigrationDB(str(tmp_path / "old.db"))
    with d.write() as c:
        c.execute("CREATE TABLE cap_batches (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL DEFAULT '', users TEXT NOT NULL, "
                  "est_bytes INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'PENDING', tries INTEGER NOT NULL DEFAULT 0, "
                  "note TEXT NOT NULL DEFAULT '', started_at TEXT, stormed_at TEXT, stop_asked_at TEXT, pid INTEGER, updated_at TEXT)")
        c.execute("INSERT INTO cap_batches(name, users) VALUES ('batch-1', '[\"u@a.test\"]')")
    C.ensure_tables(d)
    assert C.view(d)["batches"][0]["services"] == ["drive"]
    d.close()


# ---- batching only when Google's limit shows ----------------------------------------------------------------------------------

def _run_job(now):
    return {"job_name": "migrate", "pid": 777, "started_at": C.iso(now - timedelta(minutes=10))}


def test_a_plain_run_is_never_batched_until_the_limit_shows(sdb):
    t = _now()
    assert C.auto_plan(sdb, [_run_job(t)], t)["do"] == "idle"
    assert C.has_plan(sdb.path if hasattr(sdb, "path") else sdb.conn.execute("PRAGMA database_list").fetchone()[2]) is False


def test_refusals_across_the_tenant_stop_the_run_and_cut_the_plan(sdb):
    t = _now()
    for i, u in enumerate(USERS * 20):
        sdb.log_audit(u, f"f{i}", "file", "FAILED", "HTTP 403 (userRateLimitExceeded)")
    act = C.auto_plan(sdb, [_run_job(t)], t)
    assert act["do"] == "stop" and act["pids"] == [777] and "3 user(s)" in act["why"]
    assert C._get(sdb, "wake_at") and C.view(sdb)["batches"]
    # the run goes, the schedule takes over: it sleeps, then starts the first batch
    assert C.tick(sdb, [], t + timedelta(minutes=1))["do"] == "idle"
    assert C.tick(sdb, [], C.parse(C._get(sdb, "wake_at")) + timedelta(seconds=5))["do"] == "start"


def test_one_user_refused_while_others_copy_is_not_the_tenants_limit(sdb):
    t = _now()
    _refuse(sdb, C.STORM_FAILS + 5)                                    # all u1
    for i, u in enumerate(USERS[1:] * 5):
        sdb.log_audit(u, f"ok{i}", "file", "SUCCESS", None)
    assert C.auto_plan(sdb, [_run_job(t)], t)["do"] == "idle"


def test_a_run_alone_on_one_user_that_is_refused_is_the_limit(sdb):
    t = _now()
    _refuse(sdb, C.STORM_FAILS + 5)
    assert C.auto_plan(sdb, [_run_job(t)], t)["do"] == "stop"


def test_auto_batching_can_be_switched_off(sdb, monkeypatch):
    monkeypatch.setattr(C, "AUTO", False)
    t = _now()
    _refuse(sdb, C.STORM_FAILS + 5)
    assert C.auto_plan(sdb, [_run_job(t)], t)["do"] == "idle"


def _delivered(sdb, *users, verdict="COUNTS_MATCH"):
    with sdb.write() as c:
        c.execute("CREATE TABLE IF NOT EXISTS mail_count_checks (checked_at TEXT NOT NULL, report TEXT NOT NULL)")
        c.execute("INSERT INTO mail_count_checks VALUES (?,?)", ("2026-12-01T00:00:00Z", json.dumps(
            {"users": [{"source": u, "verdict": verdict} for u in users]})))


def test_while_drive_sleeps_the_link_mail_whose_files_have_landed_is_rewritten_once_for_delivered_mailboxes(sdb):
    _plan(sdb, USERS)
    C.set_first_wake(sdb, _now() + timedelta(hours=5))
    C._put(sdb, "options", json.dumps({"sleep_services": ["link_rewrite"]}))
    _delivered(sdb, USERS[0], USERS[1])
    t = _now()
    act = C.tick(sdb, [], t)
    assert act["do"] == "start" and json.loads(act["batch"]["services"]) == ["link_rewrite"]
    assert json.loads(act["batch"]["users"]) == [USERS[0], USERS[1]]                     # not the undelivered mailbox
    assert C.tick(sdb, [{"job_name": "link-rewrite", "pid": 9}], t + timedelta(seconds=60))["do"] == "idle"
    assert C.tick(sdb, [], t + timedelta(minutes=10))["do"] == "idle"                    # ended: asleep again, not asked twice
    assert C.view(sdb)["batches"][-1]["status"] == "DONE" and "final pass" in C.view(sdb)["batches"][-1]["note"]


def test_a_mailbox_whose_count_is_short_is_not_given_to_the_link_rewrite(sdb):
    _delivered(sdb, USERS[0], verdict="TARGET_SHORT")
    assert C.mail_delivered_users(sdb) == []


def test_a_plan_made_on_the_limit_includes_the_link_rewrite_among_its_sleep_work(sdb):
    t = _now()
    _refuse(sdb, C.STORM_FAILS + 5)
    C.auto_plan(sdb, [_run_job(t)], t)
    assert "link_rewrite" in C.options(sdb)["sleep_services"]


def test_sleep_work_still_running_at_the_wake_time_is_stopped_so_the_drive_batch_starts(sdb):
    _plan(sdb, USERS)
    wake = _now() + timedelta(hours=1)
    C.set_first_wake(sdb, wake)
    C._put(sdb, "options", json.dumps({"sleep_services": ["link_rewrite"]}))
    _delivered(sdb, USERS[0])
    t = _now()
    assert C.tick(sdb, [], t)["do"] == "start"                                        # the sleep work starts
    job = {"job_name": "link-rewrite", "pid": 9}
    assert C.tick(sdb, [job], t + timedelta(minutes=30))["do"] == "idle"              # asleep, still working
    stop = C.tick(sdb, [job], wake + timedelta(seconds=5))
    assert stop["do"] == "stop" and stop["pids"] == [9] and "sleep work stops" in stop["why"]
    assert C.tick(sdb, [job], wake + timedelta(seconds=20))["do"] == "idle"           # asked once
    assert C.tick(sdb, [job], wake + timedelta(seconds=5 + C.FORCE_AFTER_SEC + 5))["do"] == "force_stop"
    nxt = C.tick(sdb, [], wake + timedelta(minutes=5))                                # gone: the Drive batch starts
    assert nxt["do"] == "start" and nxt["batch"]["name"] == "batch-1"


def test_a_retry_wait_is_not_a_sleep_at_the_limit_so_no_sleep_work_starts(sdb):
    _plan(sdb, USERS)
    C._put(sdb, "options", json.dumps({"sleep_services": ["contacts", "tasks"]}))
    _done(sdb, USERS[1], "drive")
    t = _now()
    assert C.tick(sdb, [], t)["do"] == "start"                                     # batch-1
    after = C.tick(sdb, [], t + timedelta(minutes=10))                              # ended with users left: retry wait
    assert after["do"] == "idle" and C._get(sdb, "wake_kind") == "retry"
    assert C.tick(sdb, [], t + timedelta(minutes=11))["do"] == "idle"               # no contacts/tasks during it
