"""The watcher: what it notices, what it writes down, and what it refuses to
assume. The rules that matter are the ones that stop it lying -- an exit code
nobody observed is not zero, a clean exit with a failing report is still an
incident, and one recurring problem is one incident, not a hundred."""
from __future__ import annotations

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

import control_plane_db as cpdb
import notify
import run_watch as W
from db import MigrationDB


@pytest.fixture
def cp(tmp_path, monkeypatch):
    path = str(tmp_path / "cp.db")
    cpdb.apply_migrations(path)
    monkeypatch.setattr(cpdb, "_db_path", lambda: path)
    monkeypatch.setattr(W, "INCIDENT_DIR", str(tmp_path / "incidents"))
    sent = []
    monkeypatch.setattr(notify, "send", lambda *a, **k: sent.append((a, k)) or [])
    return sent


class Box:
    """A stand-in for the admission table and everything around it."""
    def __init__(self):
        self.jobs = []
        self.rc = {}
        self.reports = {}
        self.made = []
        self.tail = []

    def watcher(self, **kw):
        def make_report(aid, name, kind, run):
            self.made.append((aid, name, kind, run))
            if isinstance(self.reports.get(name), Exception):
                raise self.reports[name]
            return self.reports.get(name)
        return W.Watcher(list_active=lambda: list(self.jobs), is_live=lambda j: True,
                         make_report=make_report, rc_for=lambda a, n, s: self.rc.get(n),
                         transcript_for=lambda a, n: self.tail, **kw)


def job(name="migrate", account=2, pid=100):
    return {"account_id": account, "job_name": name, "pid": pid, "started_at": "2026-09-26T01:00:00.000Z"}


def report(verdict="PASS", failing=()):
    results = [{"id": i, "status": "fail", "display": "x", "threshold": "y", "metric": "m.x"} for i in failing]
    return {"id": "migration-20260926T020000Z", "verdict": verdict, "facts": {"failures": []},
            "benchmarks": {"counts": {}, "results": results}, "suspected": []}


class TestRunsAreObserved:
    def test_a_process_that_appears_is_a_run_that_started(self, cp):
        b = Box(); w = b.watcher(); b.jobs = [job()]
        w.tick()
        assert [(r["job_name"], r["pid"]) for r in W.open_runs()] == [("migrate", 100)]

    def test_watching_the_same_run_again_does_not_start_it_again(self, cp):
        b = Box(); w = b.watcher(); b.jobs = [job()]
        w.tick(); w.tick(); w.tick()
        assert len(W.open_runs()) == 1

    def test_a_process_that_disappears_is_a_run_that_finished_with_the_observed_exit(self, cp):
        b = Box(); w = b.watcher(); b.jobs = [job()]
        w.tick()
        b.jobs, b.rc = [], {"migrate": 0}
        w.tick()
        assert W.open_runs() == []
        with cpdb.ro() as c:
            f = c.execute("SELECT * FROM run_events WHERE event='finished'").fetchone()
        assert f["rc"] == 0 and f["handled_at"] is not None

    def test_an_exit_nobody_saw_is_recorded_as_unknown_never_as_zero(self, cp):
        clock = [1000.0]
        b = Box(); w = b.watcher(now=lambda: clock[0]); b.jobs = [job()]
        w.tick(); b.jobs = []
        w.tick()
        assert len(W.open_runs()) == 1          # its launcher may still record the real code
        clock[0] += W.RC_GRACE_SEC
        w.tick()
        with cpdb.ro() as c:
            f = c.execute("SELECT rc, detail FROM run_events WHERE event='finished'").fetchone()
        assert f["rc"] is None and "no exit code was observed" in f["detail"]

    def test_a_run_that_ended_while_the_watcher_was_not_running_is_still_noticed(self, cp):
        """State is in the database, so a restart loses nothing."""
        clock = [1000.0]
        b = Box(); b.jobs = [job()]
        b.watcher(now=lambda: clock[0]).tick()     # first watcher sees it start, then "dies"
        b.jobs = []
        w = b.watcher(now=lambda: clock[0])        # a new watcher, no memory of the first
        w.tick(); clock[0] += W.RC_GRACE_SEC; w.tick()
        assert W.open_runs() == []

    def test_the_launchers_own_exit_wins_over_the_observers_guess(self, cp):
        b = Box(); w = b.watcher(); b.jobs = [job()]
        w.tick()
        W.record_finished(2, "migrate", -6, 100)          # the waiter saw the real code
        W.record_finished(2, "migrate", None, 100)        # the observer only saw it vanish
        with cpdb.ro() as c:
            rows = c.execute("SELECT rc FROM run_events WHERE event='finished'").fetchall()
        assert [r["rc"] for r in rows] == [-6]

    def test_a_run_over_before_the_first_look_is_on_record_from_its_start(self, cp):
        """Lesson 285: whoever goes by starts never saw it, and the last catch-up of a small Workspace "had not started"."""
        argv = ["main.py", "delta", "--account-id", "2", "--services", "drive", "--user", "ann@x.example"]
        W.record_finished(2, "delta", 0, 100, "2026-09-26T01:00:00.000Z", argv=argv)
        with cpdb.ro() as c:
            rows = [dict(r) for r in c.execute("SELECT event, pid, rc, started_at, detail FROM run_events ORDER BY id")]
        assert [(r["event"], r["pid"], r["rc"]) for r in rows] == [("started", 100, None), ("finished", 100, 0)]
        assert json.loads(rows[0]["detail"]) == {"users": ["ann@x.example"], "services": ["drive"]}      # as the observer notes it
        b = Box(); w = b.watcher(); b.jobs = [job()]
        w.tick()
        W.record_finished(2, "migrate", 0, 100, argv=["main.py", "migrate"])
        with cpdb.ro() as c:
            assert c.execute("SELECT count(*) FROM run_events WHERE job_name='migrate' AND event='started'").fetchone()[0] == 1

    def test_a_slot_freed_before_the_exit_waits_for_the_launchers_code(self, cp):
        """Live: main.py releases its slot just before it exits; the observer's
        "unobserved" used to win the row, so a crash at the very end opened nothing."""
        b = Box(); w = b.watcher(); b.jobs = [job()]
        w.tick(); b.jobs = []
        w.tick()                                           # gone, no code yet: wait
        W.record_finished(2, "migrate", -9, 100)          # the launcher's waiter
        w.tick()
        with cpdb.ro() as c:
            rows = c.execute("SELECT rc FROM run_events WHERE event='finished'").fetchall()
        assert [r["rc"] for r in rows] == [-9]
        assert [i["kind"] for i in W.list_incidents()] == ["crashed"]

    def test_a_recycled_pid_is_a_new_run(self, cp):
        b = Box(); w = b.watcher(); b.jobs = [job(pid=100)]
        w.tick(); b.jobs = []; w.tick()
        b.jobs = [job(pid=100)]; w.tick()
        assert len(W.open_runs()) == 1


class TestFinishedRuns:
    def _finish(self, b, w, rc):
        b.jobs = [job()]; w.tick(); b.jobs = []; b.rc = {"migrate": rc}; w.tick()

    def test_a_clean_run_with_a_passing_report_raises_no_incident(self, cp):
        b = Box(); b.reports["migrate"] = report("PASS"); w = b.watcher()
        self._finish(b, w, 0)
        assert W.list_incidents() == []
        assert b.made[0][2] == "migration" and b.made[0][3]["returnCode"] == 0

    def test_an_unverified_run_is_not_an_incident_by_itself(self, cp):
        b = Box(); b.reports["migrate"] = report("UNVERIFIED"); w = b.watcher()
        self._finish(b, w, 0)
        assert W.list_incidents() == []

    def test_a_crash_is_an_incident_with_a_brief_a_claude_can_start_from(self, cp):
        b = Box(); b.reports["migrate"] = report("FAIL", ["users_failed"]); b.tail = ["Traceback (most recent call last):"]
        w = b.watcher()
        self._finish(b, w, -6)
        inc, = W.list_incidents()
        assert inc["kind"] == "crashed" and inc["severity"] == "error" and "signal 6" in inc["title"]
        brief = W.read_brief(inc["id"])
        assert "exit code: `-6`" in brief and "Do not deploy without asking" in brief
        assert "users_failed" in brief and "Traceback" in brief and "CLAUDE.md" in brief

    def test_a_clean_exit_with_a_failing_report_is_still_an_incident(self, cp):
        b = Box(); b.reports["migrate"] = report("FAIL", ["item_failure_rate", "users_failed"]); w = b.watcher()
        self._finish(b, w, 0)
        inc, = W.list_incidents()
        assert inc["kind"] == "verdict_fail" and "clean exit is not a good run" in inc["summary"]

    def test_a_crash_is_still_an_incident_when_the_report_itself_could_not_be_built(self, cp):
        b = Box(); b.reports["migrate"] = RuntimeError("ledger locked"); w = b.watcher()
        self._finish(b, w, 1)
        inc, = W.list_incidents()
        assert inc["kind"] == "crashed" and "No report could be built" in inc["summary"]

    def test_a_finished_run_is_handled_once(self, cp):
        b = Box(); b.reports["migrate"] = report("PASS"); w = b.watcher()
        self._finish(b, w, 0)
        w.tick(); w.tick()
        assert len(b.made) == 1

    def test_jobs_without_a_report_kind_make_none(self, cp):
        b = Box(); w = b.watcher()
        b.jobs = [job("reset target")]; w.tick(); b.jobs = []; b.rc = {"reset target": 0}; w.tick()
        assert b.made == []

    def test_a_finished_seed_gets_a_seed_report(self, cp):
        b = Box(); b.reports["seed"] = report("PASS"); w = b.watcher()
        b.jobs = [job("seed")]; w.tick(); b.jobs = []; b.rc = {"seed": 0}; w.tick()
        assert b.made[0][2] == "seed"


class TestListRuns:
    """A History page's whole data source: every run, paired and newest first --
    unlike open_runs/unhandled_finished above, which only ever look at what an
    incident needs to decide."""

    def test_a_finished_run_is_one_paired_entry(self, cp):
        W.record_started(2, "migrate", 100, "2026-09-26T01:00:00Z")
        W.record_finished(2, "migrate", 0, 100, detail="all clean")
        runs = W.list_runs(2)
        assert len(runs) == 1
        r = runs[0]
        assert r["jobName"] == "migrate" and r["rc"] == 0 and r["running"] is False
        assert r["startedAt"] == "2026-09-26T01:00:00Z" and r["detail"] == "all clean"
        assert r["finishedAt"]   # the 'finished' event's own timestamp, not blank

    def test_a_started_run_with_no_finish_yet_is_shown_as_running(self, cp):
        W.record_started(2, "migrate", 100)
        r, = W.list_runs(2)
        assert r["running"] is True and r["finishedAt"] is None and r["rc"] is None

    def test_only_this_accounts_runs_come_back(self, cp):
        W.record_started(2, "migrate", 100); W.record_finished(2, "migrate", 0, 100)
        W.record_started(3, "seed", 200); W.record_finished(3, "seed", 0, 200)
        assert [r["jobName"] for r in W.list_runs(2)] == ["migrate"]
        assert [r["jobName"] for r in W.list_runs(3)] == ["seed"]

    def test_newest_first(self, cp):
        W.record_started(2, "migrate", 100, "2026-09-26T01:00:00Z")
        W.record_finished(2, "migrate", 0, 100)
        W.record_started(2, "seed", 101, "2026-09-27T01:00:00Z")
        W.record_finished(2, "seed", 0, 101)
        assert [r["jobName"] for r in W.list_runs(2)] == ["seed", "migrate"]

    def test_newest_first_with_mixed_timestamp_precision(self, cp):
        W.record_started(2, "migrate", 100, "2026-09-26T01:00:00Z")
        W.record_finished(2, "migrate", 0, 100)
        W.record_finished(2, "verify", 0, 101, started_at="2026-09-26T01:00:00.997Z")
        run, = W.list_runs(2, limit=1)
        assert run["pid"] == 101

    def test_a_recycled_pid_pairs_each_run_with_its_own_started_event(self, cp):
        """Two separate runs of the same job, same pid, one after another -- not one
        run matched to the wrong started event, and not the two collapsed into one."""
        W.record_started(2, "migrate", 100, "2026-09-26T01:00:00Z")
        W.record_finished(2, "migrate", 0, 100, detail="first")
        W.record_started(2, "migrate", 100, "2026-09-26T02:00:00Z")
        W.record_finished(2, "migrate", 1, 100, detail="second")
        runs = sorted(W.list_runs(2), key=lambda r: r["startedAt"])
        assert [r["startedAt"] for r in runs] == ["2026-09-26T01:00:00Z", "2026-09-26T02:00:00Z"]
        assert [r["detail"] for r in runs] == ["first", "second"]

    def test_a_negative_rc_is_carried_through_not_folded_into_zero(self, cp):
        W.record_started(2, "migrate", 100)
        W.record_finished(2, "migrate", -6, 100)
        r, = W.list_runs(2)
        assert r["rc"] == -6

    def test_the_limit_is_honoured(self, cp):
        for i in range(5):
            W.record_started(2, "migrate", i, f"2026-09-26T0{i}:00:00Z")
            W.record_finished(2, "migrate", 0, i)
        assert len(W.list_runs(2, limit=2)) == 2

    def test_no_runs_is_an_empty_list_not_an_error(self, cp):
        assert W.list_runs(2) == []

    def test_clean_catch_ups_in_a_row_are_one_row_and_any_other_run_keeps_them_apart(self):
        """One every half hour filled the History's latest 200 within two days (lesson 215)."""
        run = lambda name, at, rc=0: {"jobName": name, "startedAt": at, "rc": rc}      # noqa: E731
        runs = [run("dms", 11, None), run("delta", 10), run("dms", 9), run("delta", 8), run("dms", 7), run("delta", 6),
                run("delta", 5, 1), run("delta", 4), run("migrate", 3), run("delta", 2)]
        assert [(r["jobName"], r["startedAt"], r.get("times"), r.get("since")) for r in W.fold_repeats(runs)] == [
            ("dms", 11, None, None), ("delta", 10, 3, 6), ("dms", 9, 2, 7), ("delta", 5, None, None),
            ("delta", 4, None, None), ("migrate", 3, None, None), ("delta", 2, None, None)]


def test_a_clean_catch_up_of_a_client_on_a_schedule_sends_no_note(cp):
    """Every half hour is up to 48 a day; one that failed still opens its incident (lesson 215)."""
    import catch_up
    b = Box(); b.reports["delta"] = report("PASS"); w = b.watcher()

    def notes(account, pid, rc=0):
        cp.clear()
        b.jobs = [job("delta", account, pid)]; w.tick(); b.jobs = []; b.rc = {"delta": rc}; w.tick()
        return len(cp)
    catch_up.set_every(2, 0.5, "boss")
    assert notes(2, 100) == 0
    assert notes(3, 101) == 1             # no schedule: somebody started it
    assert notes(2, 102, rc=1) == 1


class TestIncidents:
    def _open(self, fp="fp1", **kw):
        return W.open_incident(kind="crashed", title="t", summary="s", account_id=2, job_name="migrate",
                               fingerprint=fp, **kw)

    def test_the_same_problem_is_one_incident_with_a_count(self, cp):
        first, new1 = self._open(); again, new2 = self._open()
        assert first == again and new1 and not new2
        assert W.get_incident(first)["occurrences"] == 2

    def test_only_a_new_incident_notifies(self, cp):
        self._open(); self._open(); self._open()
        assert len(cp) == 1

    def test_different_problems_are_different_incidents(self, cp):
        a, _ = self._open("a"); b, _ = self._open("b")
        assert a != b

    def test_a_resolved_problem_that_comes_back_is_new(self, cp):
        a, _ = self._open()
        W.set_status(a, "resolved", "fixed in abc123")
        b, new = self._open()
        assert new and b != a and W.get_incident(a)["note"] == "fixed in abc123"

    def test_an_acknowledged_incident_still_absorbs_repeats(self, cp):
        a, _ = self._open(); W.set_status(a, "acknowledged")
        b, new = self._open()
        assert a == b and not new

    def test_a_worse_repeat_raises_the_severity(self, cp):
        a, _ = self._open(severity="warn"); self._open(severity="error")
        assert W.get_incident(a)["severity"] == "error"

    def test_new_incidents_appear_in_the_feed_a_session_can_tail(self, cp):
        self._open()
        feed = open(os.path.join(W.INCIDENT_DIR, "feed.log")).read()
        assert "INCIDENT #1 error crashed account=2 job=migrate" in feed and "brief:" in feed

    def test_the_list_filters_by_status_and_account(self, cp):
        a, _ = self._open("a"); W.open_incident(kind="k", title="o", summary="", account_id=9,
                                                 job_name="x", fingerprint="z")
        W.set_status(a, "resolved")
        assert [i["account_id"] for i in W.list_incidents(status="open")] == [9]
        assert [i["id"] for i in W.list_incidents(account_id=2)] == [a]

    def test_a_bad_status_is_refused(self, cp):
        a, _ = self._open()
        with pytest.raises(ValueError):
            W.set_status(a, "fixed-ish")

    def test_one_written_for_a_person_stays_the_same_one_until_it_is_closed(self, cp):
        """A day later a second "Some people have no Drive ..." stood beside the first (lesson 316)."""
        def say(title="Some people have no Drive", kind="domain_rename"):
            return W.open_incident(kind=kind, title=title, summary="s", account_id=2, job_name="domain-rename", fingerprint=f"{kind}:2:services")
        for kind, same in (("domain_rename", True), ("crashed", False)):
            first, _ = say(kind=kind)
            with cpdb.rw() as c:
                c.execute("UPDATE incidents SET last_seen_at='2026-12-01T00:00:00.000Z' WHERE id=?", (first,))
            again, new = say("Nobody has their Drive", kind)
            assert (again == first) is same and new is not same
            assert W.get_incident(again)["title"] == "Nobody has their Drive"      # it says what is true now

    def test_said_by_many_in_the_same_instant_it_is_one(self, cp):
        """Two people's passes found it at once; each saw that nobody had said it yet."""
        ready = threading.Barrier(8)

        def say(_):
            ready.wait()
            return self._open()[0]
        with ThreadPoolExecutor(8) as pool:
            assert len(set(pool.map(say, range(8)))) == 1
        assert W.list_incidents("open", account_id=2)[0]["occurrences"] == 8

    def test_only_a_refused_migration_or_catch_up_waits_for_a_person(self, cp):
        def refused(name):
            W.open_incident(kind="crashed", title=W.NO_START.get(name, f"{name} could not start"), summary="", account_id=2, job_name=name,
                            fingerprint=f"crashed:2:{name}:2")
        refused("delta"); refused("verify-tenant")
        assert [i["title"] for i in W.waiting_for_a_person(2)] == ["A catch-up could not start"]
        W.open_incident(kind="watch_signins", title="Nobody's sign-in works any more", summary="", account_id=2, job_name="oversight",
                        fingerprint="oversight:watch_signins:2:nobody")
        assert [i["title"] for i in W.waiting_for_a_person(2)] == ["Nobody's sign-in works any more"]      # which says why

    def test_fingerprints_ignore_the_parts_that_vary(self):
        a = W.normalise("HTTP 403 for tom@x.com file 1A2b3C4d5E6f7G8h9I0j quota 5")
        b = W.normalise("HTTP 403 for ann@y.org file ZZZZZZZZZZZZZZZZZZZZ quota 92")
        assert a == b


@pytest.fixture
def ledger(tmp_path):
    d = MigrationDB(str(tmp_path / "m.db"))
    yield d
    d.close()


def _fail(d, n, msg="HTTP 403 storageQuotaExceeded", status="FAILED", start=0):
    for i in range(n):
        d.conn.execute("INSERT INTO audit_log(source_user,item_id,item_type,status,error_message) VALUES(?,?,?,?,?)",
                       (f"u{i % 3}@a.com", f"i{start + i}", "file", status, msg))
    d.conn.commit()


class TestABurstOfFailuresWhileRunning:
    def _w(self, b, ledger):
        return b.watcher(ledger_path_for=lambda a: ledger.db_path if hasattr(ledger, "db_path") else ledger.conn.execute("PRAGMA database_list").fetchone()[2])

    def test_the_first_look_is_a_baseline_not_a_burst(self, cp, ledger):
        _fail(ledger, 500)                              # history from before the watcher looked
        b = Box(); b.jobs = [job()]
        self._w(b, ledger).tick()
        assert W.list_incidents() == []

    def test_a_burst_of_new_failures_is_an_incident_mid_run(self, cp, ledger):
        b = Box(); b.jobs = [job()]; w = self._w(b, ledger)
        w.tick()
        _fail(ledger, 40)
        w.tick()
        inc, = W.list_incidents()
        assert inc["kind"] == "failing" and inc["severity"] == "warn" and "storageQuotaExceeded" in inc["title"]
        assert "40 new failures" in inc["summary"]

    def test_a_handful_of_failures_is_normal(self, cp, ledger):
        b = Box(); b.jobs = [job()]; w = self._w(b, ledger)
        w.tick(); _fail(ledger, 5); w.tick()
        assert W.list_incidents() == []

    def test_a_flood_is_an_error(self, cp, ledger):
        b = Box(); b.jobs = [job()]; w = self._w(b, ledger)
        w.tick(); _fail(ledger, 300); w.tick()
        assert W.list_incidents()[0]["severity"] == "error"

    def test_a_sustained_burst_is_one_incident_counting_up(self, cp, ledger):
        b = Box(); b.jobs = [job()]; w = self._w(b, ledger)
        w.tick()
        for i in range(3):
            _fail(ledger, 30, start=1000 * (i + 1)); w.tick()
        inc, = W.list_incidents()
        assert inc["occurrences"] == 3

    def test_blocked_rows_count_as_failures_and_successes_do_not(self, cp, ledger):
        b = Box(); b.jobs = [job()]; w = self._w(b, ledger)
        w.tick(); _fail(ledger, 60, status="SUCCESS"); w.tick()
        assert W.list_incidents() == []
        _fail(ledger, 30, status="BLOCKED", msg="Mail service not enabled", start=5000); w.tick()
        assert len(W.list_incidents()) == 1


class TestASeedsLog:
    def _log(self, tmp_path):
        p = tmp_path / "seed.log"; p.write_text("Seeding 300 users\n")
        return str(p)

    def test_a_traceback_in_the_log_is_an_incident(self, cp, tmp_path):
        p = self._log(tmp_path); b = Box(); b.jobs = [job("seed")]
        w = b.watcher(log_path_for=lambda a, n: p)
        w.tick()
        with open(p, "a") as fh:
            fh.write("Traceback (most recent call last):\n  File 'x.py', line 1\nKeyError: 'usageInDrive'\n")
        w.tick()
        inc, = W.list_incidents()
        assert inc["kind"] == "traceback" and "KeyError" in inc["summary"]

    def test_a_burst_of_warnings_is_an_incident(self, cp, tmp_path):
        p = self._log(tmp_path); b = Box(); b.jobs = [job("seed")]
        w = b.watcher(log_path_for=lambda a, n: p)
        w.tick()
        with open(p, "a") as fh:
            fh.write("".join(f"  ! chat for u{i}@x: HTTP 404\n" for i in range(20)))
        w.tick()
        inc, = W.list_incidents()
        assert inc["kind"] == "failing" and "chat" in inc["title"]

    def test_ordinary_progress_lines_are_ignored(self, cp, tmp_path):
        p = self._log(tmp_path); b = Box(); b.jobs = [job("seed")]
        w = b.watcher(log_path_for=lambda a, n: p)
        w.tick()
        with open(p, "a") as fh:
            fh.write("".join(f"  [u{i}@x] done in 4s: 12 files\n" for i in range(50)))
        w.tick()
        assert W.list_incidents() == []

    def test_a_restarted_log_is_a_baseline_again(self, cp, tmp_path):
        p = self._log(tmp_path); b = Box(); b.jobs = [job("seed")]
        w = b.watcher(log_path_for=lambda a, n: p)
        with open(p, "a") as fh:
            fh.write("x" * 500)
        w.tick()
        with open(p, "w") as fh:
            fh.write("Traceback (most recent call last):\n")     # smaller than before
        w.tick()
        assert W.list_incidents() == []


def test_which_jobs_earn_a_report():
    assert W.report_kind("migrate") == "migration" and W.report_kind("delta") == "migration"
    assert W.report_kind("tally") is None      # an input to a report, not a run
    assert W.report_kind("seed") == "seed" and W.report_kind("seed top-up") == "seed"
    assert W.report_kind("reset target") is None and W.report_kind("setup") is None


class TestTheRealSeedThatPassedWhileUsersWereRefused:
    """End to end, with the real report code and a transcript in the seeder's real
    format: a 300-user fill ended "Topped up 300/300" with exit 0 while 13 users'
    uploads were refused. It was reported PASS and nobody was told. Now the same
    run must open an incident, because a clean exit is not a good run."""

    def test_a_fill_with_refused_users_opens_an_incident_at_exit_zero(self, cp, settings):
        import run_report as RR
        from tests.test_seed_report import fill
        transcript = fill(n_ok=287, n_bad=13)

        def make_report(aid, name, kind, run):
            return RR.build_report(RR.collect_seed_facts(settings, run=run, transcript=transcript), account_id=aid)

        b = Box()
        w = W.Watcher(list_active=lambda: list(b.jobs), is_live=lambda j: True, make_report=make_report,
                      rc_for=lambda a, n, s: 0, transcript_for=lambda a, n: transcript[-40:])
        b.jobs = [job("seed")]; w.tick(); b.jobs = []; w.tick()
        inc, = W.list_incidents()
        assert inc["kind"] == "verdict_fail" and "fill_users_failed" in inc["title"]
        brief = W.read_brief(inc["id"])
        assert "storageQuotaExceeded" in brief and "POOL ran out" in brief


class TestIncidentsCloseThemselves:
    """An incident closes when its own condition clears -- a later run, the ledger, the
    mirror's state -- and says why. Live: #16 (held deletions) and #17 (mirror lag)
    stayed open long after both had cleared."""

    def _open(self, kind, job="migrate", fp=None, aid=2):
        return W.open_incident(kind=kind, title="t", summary="s", account_id=aid, job_name=job,
                               fingerprint=fp or f"{kind}:{aid}:{job}")[0]

    def _ledger(self, tmp_path):
        path = str(tmp_path / "ledger.db")
        MigrationDB(path).close()
        return lambda aid: path

    def test_a_crash_closes_when_a_later_run_of_that_job_exits_0(self, cp, tmp_path):
        i = self._open("crashed")
        W.record_finished(2, "migrate", 1, pid=5)            # failed again: still open
        assert W.sweep_cleared(self._ledger(tmp_path)) == []
        W.record_finished(2, "delta", 0, pid=6)              # another job: still open
        W.record_finished(2, "migrate", 0, pid=7)
        assert [x[0] for x in W.sweep_cleared(self._ledger(tmp_path))] == [i]
        inc = W.get_incident(i)
        assert inc["status"] == "resolved" and "exited 0" in inc["note"]
        assert f"RESOLVED #{i} automatically" in open(W.feed_path()).read()

    def test_the_follow_ons_a_failed_run_left_out_close_with_its_next_clean_run(self, cp, tmp_path):
        """Lesson 220: 15 catch-ups had started their import since, and "dms not started" was still open."""
        i = self._open("follow_on_skipped", job="delta")
        W.record_finished(2, "delta", 1, pid=5)
        assert W.sweep_cleared(self._ledger(tmp_path)) == []
        W.record_finished(2, "delta", 0, pid=6)
        assert [x[0] for x in W.sweep_cleared(self._ledger(tmp_path))] == [i]

    def test_a_failed_benchmark_closes_when_a_later_report_passes_that_check(self, cp, tmp_path, monkeypatch):
        import run_report
        i = self._open("verdict_fail", fp="verdict:2:migrate:items_per_min_per_worker")
        reports = [{"id": "r0", "kind": "migration", "verdict": "UNVERIFIED", "generatedAt": "2099-01-01T00:00:00Z"}]
        full = {"r0": {"benchmarks": {"results": [{"id": "items_per_min_per_worker", "status": "fail"}]}}}
        monkeypatch.setattr(run_report, "list_reports", lambda aid: reports)
        monkeypatch.setattr(run_report, "load_report", lambda aid, rid: full.get(rid))
        assert W.sweep_cleared(self._ledger(tmp_path)) == []
        reports.insert(0, {"id": "r1", "kind": "migration", "verdict": "UNVERIFIED", "generatedAt": "2099-01-02T00:00:00Z"})
        full["r1"] = {"benchmarks": {"results": [{"id": "items_per_min_per_worker", "status": "pass"},
                                                  {"id": "count_parity", "status": "unknown"}]}}
        assert W.sweep_cleared(self._ledger(tmp_path)) == [
            (i, "a later report (r1) passes items_per_min_per_worker")]

    def test_a_failed_benchmark_closes_on_a_later_passing_report(self, cp, tmp_path, monkeypatch):
        import run_report
        monkeypatch.setattr(run_report, "load_report", lambda aid, rid: None)
        i = self._open("verdict_fail")
        reports = [{"id": "r1", "kind": "migration", "verdict": "FAIL", "generatedAt": "2099-01-01T00:00:00Z"}]
        monkeypatch.setattr(run_report, "list_reports", lambda aid: reports)
        assert W.sweep_cleared(self._ledger(tmp_path)) == []
        reports.append({"id": "r2", "kind": "migration", "verdict": "PASS", "generatedAt": "2099-01-02T00:00:00Z"})
        assert W.sweep_cleared(self._ledger(tmp_path))[0][0] == i

    def test_a_failure_burst_closes_once_none_of_it_is_left(self, cp, tmp_path):
        ledger = self._ledger(tmp_path)
        msg = "HttpError 500 when copying 1abcdefghijklmnopqrstuvwxyz0123"
        db = MigrationDB(ledger(2))
        db.log_audit("u@a.com", "f1", "file", "FAILED", msg)
        i = self._open("failing", fp=f"failing:2:migrate:{W.normalise(msg)}")
        assert W.sweep_cleared(ledger) == []
        db.log_audit("u@a.com", "f1", "file", "SUCCESS", "")
        assert W.sweep_cleared(ledger)[0] == (i, "none of these failures is left in the ledger")

    def test_held_deletions_close_once_nothing_waits(self, cp, tmp_path):
        ledger = self._ledger(tmp_path)
        db = MigrationDB(ledger(2))
        cyc = db.mirror_cycle_start(1)
        did = db.mirror_record_deletion(cyc, {"service": "drive", "source_user": "u", "target_user": "t",
                                              "item_type": "file", "item_id": "f", "target_id": "t1",
                                              "container": None, "name": "n"}, "awaiting", "over the cap")
        i = self._open("mirror_deletions_held", job="mirror")
        assert W.sweep_cleared(ledger) == []
        db.set_mirror_deletion(did, "applied", "binned")
        assert W.sweep_cleared(ledger)[0][0] == i

    def test_mirror_lag_closes_when_the_mirror_is_off(self, cp, tmp_path):
        i = self._open("mirror_lag", job="mirror")
        assert W.sweep_cleared(self._ledger(tmp_path)) == [(i, "the mirror was switched off")]

    def test_dms_not_started_closes_only_once_the_dms_is_really_going(self, cp, tmp_path, monkeypatch):
        """8 Nov 2026: a DMS stopped a minute after launch, still signing in, closed this as "started", and the
        hourly retry never asked again. Launching is not evidence; running half an hour, finishing, or a person's
        Stop is."""
        i = self._open("dms_not_started", job="dms")
        assert W.sweep_cleared(self._ledger(tmp_path)) == []
        W.record_started(2, "dms", 9)
        assert W.sweep_cleared(self._ledger(tmp_path)) == []                 # just launched: not yet
        monkeypatch.setattr(W, "DMS_SETTLE_SEC", 0)
        assert W.sweep_cleared(self._ledger(tmp_path))[0][0] == i            # still running after the settle time

    def test_a_dms_that_died_on_its_own_leaves_it_open_and_a_clean_finish_closes_it(self, cp, tmp_path):
        self._open("dms_not_started", job="dms")
        W.record_started(2, "dms", 9)
        W.record_finished(2, "dms", -2, pid=9)
        assert W.sweep_cleared(self._ledger(tmp_path)) == []                 # died: the retry should ask again
        W.record_started(2, "dms", 10)
        W.record_finished(2, "dms", 0, pid=10)
        assert "finished" in W.sweep_cleared(self._ledger(tmp_path))[0][1]

    def test_a_dms_a_person_stopped_closes_it(self, cp, tmp_path):
        self._open("dms_not_started", job="dms")
        W.record_started(2, "dms", 77)
        a = cpdb.begin_action(actor="Ops <ops@x>", actor_role="operator", action="stop job", reason="deploy first",
                              target="77", params={}, node_id=None, account_id=2)
        cpdb.finish_action(a, "OK", "stopped pid 77")
        W.record_finished(2, "dms", -2, pid=77)
        assert "stopped by" in W.sweep_cleared(self._ledger(tmp_path))[0][1]

    def test_the_watcher_sweeps_on_its_own(self, cp, tmp_path):
        box = Box()
        w = box.watcher(ledger_path_for=self._ledger(tmp_path))
        i = self._open("crashed")
        W.record_finished(2, "migrate", 0, pid=7)
        assert w.tick()["closed"] == 1 and W.get_incident(i)["status"] == "resolved"


class TestAStopIsNotACrash:
    """Live: incidents #7, #8, #10 and #12 were all Stop pressed twice (SIGINT, then
    SIGKILL a few seconds later) and each read as "exited with signal 9"."""

    def _stop(self, pid, action="stop job (force)", **kw):
        a = cpdb.begin_action(actor="Ops <ops@x>", actor_role="operator", action=action,
                              reason="stuck on retries", target="external process",
                              params={"force": True, "pid": None}, account_id=2)
        cpdb.finish_action(a, "done", kw.get("detail", f"kill sent to 1 external process(es): {pid}"))

    def _killed(self, b, w, pid=100):
        b.jobs = [job(pid=pid)]; w.tick()
        b.jobs = []; b.rc = {"migrate": -9}; w.tick()

    def test_a_kill_after_a_stop_naming_its_pid_opens_nothing(self, cp):
        b = Box(); w = b.watcher()
        self._stop(100)
        self._killed(b, w)
        assert W.list_incidents() == []
        assert "STOPPED account=2 job=migrate rc=-9 by Ops <ops@x>" in open(W.feed_path()).read()

    def test_the_api_s_force_stop_counts_too(self, cp):
        b = Box(); w = b.watcher()
        self._stop(100, action="job.force-stop", detail="SIGKILL -> 100")
        self._killed(b, w)
        assert W.list_incidents() == []

    def test_a_kill_nobody_asked_for_is_still_a_crash(self, cp):
        b = Box(); w = b.watcher()
        self._stop(1000)                         # another pid: 100 must not match 1000
        self._killed(b, w)
        assert [i["kind"] for i in W.list_incidents()] == ["crashed"]
