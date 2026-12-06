"""cap_schedule: Drive in batches under Google's daily copy limit (a. -> b., Dec 2026), decided by Bitport.
tick() only decides; these tests drive it with a clock and fake live jobs through the cycle a script ran by hand."""
from datetime import datetime, timedelta, timezone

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
