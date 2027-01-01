"""A migration's catch-up schedule (catch_up.py, lesson 135): a Delta with split mail and Google's import every N
hours, counted from the account's last Delta however it started, waiting while a job of the account runs, and
stopping at approval or a recorded domain switch. infinexcreation.com ran on a box timer first (26 Dec 2026)."""
import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import catch_up
import control_plane_db as cpdb
import lifecycle
from tests.test_control_plane import cp  # noqa: F401 - the fixture
from tests.test_ui_for_ssh_ops import _signed_in

T0 = datetime(2026, 12, 26, 16, 30, tzinfo=timezone.utc)


def _delta_started(aid, at):
    with cpdb.rw() as c:
        c.execute("INSERT INTO run_events(account_id, job_name, event, pid, started_at) VALUES (?,?,?,?,?)",
                  (aid, "delta", "started", 1, at.strftime("%Y-%m-%dT%H:%M:%S.000Z")))


def test_a_new_schedule_is_due_at_once_then_every_n_hours():
    catch_up.set_every(9301, 4, "boss", now=T0)
    assert 9301 in catch_up.due(now=T0)
    catch_up.note(9301, "started: pid 1", started=True, now=T0)
    assert 9301 not in catch_up.due(now=T0 + timedelta(hours=3, minutes=59))
    assert 9301 in catch_up.due(now=T0 + timedelta(hours=4))
    assert catch_up.state(9301)["nextAt"] == "2026-12-26T20:30:00Z"


def test_any_delta_counts_so_a_click_or_a_timer_never_doubles_it():
    catch_up.set_every(9302, 4, "boss", now=T0)
    _delta_started(9302, T0 + timedelta(hours=1))         # a click, or the box timer
    s = catch_up.state(9302)
    assert s["lastCatchUpAt"] == "2026-12-26T17:30:00Z" and s["nextAt"] == "2026-12-26T21:30:00Z"
    assert 9302 not in catch_up.due(now=T0 + timedelta(hours=4))


def test_it_stops_at_approval_and_at_a_recorded_domain_switch():
    catch_up.set_every(9303, 2, "boss", now=T0)
    lifecycle.approve(9303, "boss")
    try:
        assert catch_up.state(9303)["stopped"] == "the migration is approved"
        assert 9303 not in catch_up.due(now=T0 + timedelta(days=1))
    finally:
        lifecycle.undo(9303)
    catch_up.set_every(9304, 2, "boss", now=T0)
    with cpdb.rw() as c:
        c.execute("INSERT INTO domain_renames(account_id, side, from_domain, to_domain, admin_local, recorded_by, "
                  "recorded_at) VALUES (9304,'source','a.example','old.a.example','admin','boss',?)",
                  ((T0 + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),))
    assert "domain switch" in catch_up.state(9304)["stopped"]
    assert 9304 not in catch_up.due(now=T0 + timedelta(days=1))


def test_every_half_hour():
    catch_up.set_every(9308, 0.5, "boss", now=T0)
    catch_up.note(9308, "started: pid 1", started=True, now=T0)
    assert 9308 not in catch_up.due(now=T0 + timedelta(minutes=29))
    assert 9308 in catch_up.due(now=T0 + timedelta(minutes=30))
    assert catch_up.state(9308)["nextAt"] == "2026-12-26T17:00:00Z"
    assert [catch_up.words(h) for h in (0.5, 1, 4)] == ["every half hour", "every hour", "every 4 hours"]


def test_a_table_that_only_took_whole_hours_is_made_again_with_its_rows(tmp_path):
    """The live table refused half an hour: its CHECK said 1 to 168 (lesson 215)."""
    path = str(tmp_path / "older.db")
    row = (13, 4, "boss", "2026-12-26T16:44:08Z", "2026-12-30T07:45:22Z", "started: pid 1")
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE catch_up_schedules (account_id INTEGER PRIMARY KEY, every_hours INTEGER NOT NULL "
                  "CHECK (every_hours BETWEEN 1 AND 168), set_by TEXT NOT NULL, set_at TEXT NOT NULL, "
                  "last_started_at TEXT, last_result TEXT)")
        c.execute("INSERT INTO catch_up_schedules VALUES (?,?,?,?,?,?)", row)
    c.close()
    for _ in range(2):                                    # every start of the API runs it again
        cpdb.apply_migrations(path)
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT * FROM catch_up_schedules").fetchall() == [row]
        c.execute("UPDATE catch_up_schedules SET every_hours=0.5")
        assert c.execute("SELECT every_hours FROM catch_up_schedules").fetchone() == (0.5,)
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("UPDATE catch_up_schedules SET every_hours=0.25")
    c.close()


def test_zero_turns_it_off():
    catch_up.set_every(9305, 6, "boss", now=T0)
    catch_up.set_every(9305, 0, "boss")
    assert catch_up.state(9305) == {"everyHours": 0}


def test_a_schedule_nobody_has_chosen_or_switched_off_is_undecided():
    """Nothing said that catch-ups never run until somebody chooses them (lesson 278)."""
    assert catch_up.undecided(9330)
    catch_up.set_every(9330, 4, "boss", now=T0)
    assert not catch_up.undecided(9330)
    catch_up.set_every(9330, 0, "boss", now=T0)
    assert catch_up.undecided(9330)      # no row is left; the click that switched it off is on record
    cpdb.begin_action("boss", "admin", "catch_up.settings", "nobody uses it any more", target="account:9330")
    assert not catch_up.undecided(9330) and catch_up.undecided(9331)


def _run(aid, job, at, rc, detail="", pid=7):
    with cpdb.rw() as c:
        for event, code in (("started", None), ("finished", rc)):
            c.execute("INSERT INTO run_events(account_id, job_name, event, pid, rc, started_at, detail) "
                      "VALUES (?,?,?,?,?,?,?)", (aid, job, event, pid, code, at.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                                                 detail if event == "started" else ""))


def test_the_look_back_covers_the_gap_since_the_mail_was_last_read():
    """Lesson 155: every 4 h always looked back 2 days, also after the box had been off for 5."""
    import run_watch
    assert catch_up.window_days(9307, now=T0) == 90                          # nothing recorded: all a Delta takes
    _run(9307, "migrate", T0 - timedelta(days=5), 0)
    _run(9307, "delta", T0 - timedelta(days=3), 1, pid=8)                    # failed
    _run(9307, "delta", T0 - timedelta(days=2), 0, '{"users": ["a@x"]}', 9)   # one person's
    _run(9307, "delta", T0 - timedelta(days=1), 0, '{"services": ["drive"]}', 10)      # no mail
    assert catch_up.window_days(9307, now=T0) == 7
    _run(9307, "delta", T0 - timedelta(hours=4), 0, pid=11)
    assert catch_up.window_days(9307, now=T0) == 2
    assert run_watch.partial_services(["main.py", "delta", "--services", "drive,contacts"]) == ["contacts", "drive"]
    assert run_watch.partial_services('["main.py", "delta", "--services", "gmail,calendar"]') == []
    run_watch.record_started(9307, "delta", 12, None, None, ["drive"])
    run_watch.record_finished(9307, "delta", 0, 12)
    assert catch_up.window_days(9307, now=T0 + timedelta(days=10)) == 12


def test_a_later_full_run_does_not_shorten_the_look_back():
    """Lesson 228: a full run skips whoever is finished, so it reads nothing of theirs. Counted as one that read everyone, the
    catch-up after a newcomer's looked back 2 days, and what the others changed in their calendars before was never read."""
    _run(9309, "migrate", T0 - timedelta(days=20), 0, '{"users": ["a@x"]}', 7)       # a pilot: a@x is finished since
    _run(9309, "migrate", T0 - timedelta(days=10), 1, pid=8)                         # everyone; some failed
    _run(9309, "migrate", T0 - timedelta(days=1), 0, pid=9)                          # who failed, and a newcomer
    assert catch_up.window_days(9309, now=T0) == 22
    _run(9309, "delta", T0 - timedelta(days=4), 0, pid=10)
    _run(9309, "migrate", T0 - timedelta(hours=1), 0, pid=11)
    assert catch_up.window_days(9309, now=T0) == 6


class _Response:
    def __init__(self, payload):
        self.body = json.dumps(payload).encode()


def test_a_due_catch_up_starts_a_split_delta_with_the_import_unless_the_account_is_busy(monkeypatch):
    import api_server as api
    import api_routes_adminless
    catch_up.set_every(9306, 4, "boss", now=T0)
    monkeypatch.setattr(catch_up, "due", lambda now=None: [9306])
    sent = []

    async def migrate_delta(body, op):
        sent.append((body, op))
        return _Response({"ok": True, "detail": "started pid 7"})
    monkeypatch.setattr(api_routes_adminless, "migrate_delta", migrate_delta)
    monkeypatch.setattr(api.job_admission, "list_active", lambda: [{"account_id": 9306, "job_name": "verify"}])
    asyncio.run(api._start_due_catch_ups())
    assert sent == [] and catch_up.state(9306)["lastResult"] == "waiting: a job of this account is running"
    monkeypatch.setattr(api.job_admission, "list_active", lambda: [])
    monkeypatch.setattr(api.job_queue, "waiting", lambda account_id=None: [])
    asyncio.run(api._start_due_catch_ups())
    body, op = sent[0]
    assert (body.account_id, body.mail_mode, body.catch_up, body.services) == (9306, "split", True, ["all"])
    assert op.name == "catch-up schedule set by boss" and body.reason == "scheduled catch-up, every 4 hours"
    assert catch_up.state(9306)["lastResult"] == "started: started pid 7"


def test_nothing_scheduled_starts_while_the_server_is_offline(monkeypatch):
    """Lesson 220: a catch-up started 90 seconds into a Wi-Fi drop failed; it starts in the round after the line is back."""
    import api_server as api
    import start_checks
    catch_up.set_every(9308, 0.5, "boss", now=T0)
    monkeypatch.setattr(catch_up, "due", lambda now=None: [9308])
    started = []

    async def start():
        started.append(1)
    monkeypatch.setattr(api, "_start_due_runs", start)
    monkeypatch.setattr(api, "_start_due_catch_ups", start)
    monkeypatch.setattr(start_checks, "check_network", lambda: start_checks._row("network", False, "unreachable"))
    asyncio.run(api._start_what_is_due())
    assert started == [] and catch_up.state(9308)["lastResult"] == "waiting: this server cannot reach Google"
    monkeypatch.setattr(start_checks, "check_network", lambda: start_checks._row("network", True, "up"))
    asyncio.run(api._start_what_is_due())
    assert started == [1, 1]


def test_the_setting_is_read_and_written_through_the_api(cp):
    me = _signed_in(cp, "boss11@example.com", superadmin=True)
    r = cp.put("/api/v2/catch-up", json={"reason": "client still on the old Workspace", "every_hours": 4,
                                         "account_id": me})
    assert r.json()["ok"], r.text
    v = cp.get(f"/api/v2/catch-up?account_id={me}").json()
    assert v["everyHours"] == 4 and v["setBy"] and v["stopped"] is None
    assert cp.put("/api/v2/catch-up", json={"reason": "x", "every_hours": 4}).status_code == 422   # reason too short
    r = cp.put("/api/v2/catch-up", json={"reason": "a half hour behind", "every_hours": 0.5, "account_id": me})
    assert r.status_code == 200 and "every half hour" in r.json()["detail"], r.text
    assert cp.get(f"/api/v2/catch-up?account_id={me}").json()["everyHours"] == 0.5
    for wrong in (0.3, 169, -1):
        assert cp.put("/api/v2/catch-up", json={"reason": "not a time we keep", "every_hours": wrong,
                                                "account_id": me}).status_code == 422
    assert cp.put("/api/v2/catch-up", json={"reason": "off now", "every_hours": 0, "account_id": me}).json()["ok"]
    assert cp.get(f"/api/v2/catch-up?account_id={me}").json()["everyHours"] == 0

