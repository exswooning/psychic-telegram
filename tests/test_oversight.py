"""oversight.py: each check finds the condition it was written for, says nothing when it does not hold,
and the sweep opens an incident for what holds and closes one only when its own check ran and no
longer finds it."""
from datetime import datetime, timedelta, timezone

import oversight as O
import verification_repairs
from tests.conftest import SRC_USER

NOW = datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def ctx(db, tmp_path, accounts=None, **kw):
    accounts = accounts or [{"id": 3, "source_domain": "s.example", "target_domain": "t.example"}]
    paths = {a["id"]: db.path if a["id"] == 3 else None for a in accounts}
    return O.Context(accounts=accounts, ledger_path=paths.get, logs_root=str(tmp_path / "jobs"),
                     now=kw.pop("now", NOW), **kw)


# -- repairs that never converge ----------------------------------------------------------------------
def test_repair_loop_found_after_three_runs_not_before(db, tmp_path):
    verification_repairs.ensure(db)
    with db.write() as c:
        q = ("INSERT INTO verification_repair_queue(source_user,service,finding_key,category,item_id,state,"
             "detail,first_seen,last_seen,issue) VALUES(?,?,?,?,?,?,?,?,?,?)")
        c.execute(q, (SRC_USER, "gmail", "k1", "differences", "m1", "OPEN", "{}", "2026-11-01T00:00:00Z",
                      "2026-11-07T00:00:00Z", "gmail.labels_added"))
        c.execute(q, ("kept@s.example", "gmail", "k2", "differences", "m2", "OPEN", "{}", "2026-11-01T00:00:00Z",
                      "2026-11-07T00:00:00Z", "drive.comments"))      # no automatic fix (gmail.duplicate has one since 16 Nov)
        for i in range(2):
            c.execute("INSERT INTO verification_repairs VALUES(?,?,?,?,?,?,?)",
                      (SRC_USER, f"fp{i}", "DONE", None, "2026-11-02T00:00:00Z", f"2026-11-0{i + 2}T01:00:00Z", ""))
    assert O.watch_repair_loop(ctx(db, tmp_path)) == []
    with db.write() as c:
        for i in range(3):          # a finding no repair is meant to clear (a kind with no automatic fix) never counts
            c.execute("INSERT INTO verification_repairs VALUES(?,?,?,?,?,?,?)",
                      ("kept@s.example", f"k{i}", "DONE", None, "x", f"2026-11-0{i + 2}T01:00:00Z", ""))
        c.execute("INSERT INTO verification_repairs VALUES(?,?,?,?,?,?,?)",
                  (SRC_USER, "fp9", "DONE", None, "2026-11-05T00:00:00Z", "2026-11-05T01:00:00Z", ""))
    [f] = O.watch_repair_loop(ctx(db, tmp_path))
    assert f["key"] == SRC_USER and "3 repair runs" in f["summary"]


# -- a file far past its budget ------------------------------------------------------------------------
def _job_log(tmp_path, text):
    d = tmp_path / "jobs" / "3"
    d.mkdir(parents=True, exist_ok=True)
    (d / "verify.log").write_text(text)


def test_slow_file_found_from_the_live_heartbeat(db, tmp_path):
    _job_log(tmp_path, "verify: heartbeat education@s.example | service=drive | noItemProgress=607s | "
                       "inFlight=1 | currentDocument=17xVZ currentDocumentElapsed=667s\n")
    c = ctx(db, tmp_path, active_jobs=lambda: [{"account_id": 3, "job_name": "verify"}])
    [f] = O.watch_slow_file(c)
    assert f["severity"] == "error" and "17xVZ" in f["key"]


def test_slow_file_quiet_when_within_budget_or_not_running(db, tmp_path):
    _job_log(tmp_path, "verify: heartbeat a@s.example | noItemProgress=20s | currentDocument=x "
                       "currentDocumentElapsed=40s\n")
    assert O.watch_slow_file(ctx(db, tmp_path, active_jobs=lambda: [{"account_id": 3, "job_name": "verify"}])) == []
    assert O.watch_slow_file(ctx(db, tmp_path, active_jobs=lambda: [])) == []


# -- a verdict that moved with nothing run -------------------------------------------------------------
def _verdict(db, verdict, at):
    db.save_user_verification(SRC_USER, "drive", verdict, 1, 1 if verdict == "IDENTICAL" else 0, None, {})
    with db.write() as c:
        c.execute("UPDATE user_verification SET verified_at=?", (at,))


def test_verdict_flip_with_nothing_run_is_found_and_clears_when_stable(db, tmp_path):
    state = {}
    _verdict(db, "IDENTICAL", "2026-11-07T08:00:00Z")
    assert O.watch_verdict_flip(ctx(db, tmp_path, state=state)) == []
    _verdict(db, "DIFFERENCES", "2026-11-07T09:00:00Z")
    [f] = O.watch_verdict_flip(ctx(db, tmp_path, state=state, run_events=lambda since: []))
    assert "IDENTICAL -> DIFFERENCES" in f["title"]
    _verdict(db, "DIFFERENCES", "2026-11-07T10:00:00Z")          # checked again, same answer
    assert O.watch_verdict_flip(ctx(db, tmp_path, state=state)) == []


def test_verdict_flip_explained_by_a_run_is_not_found(db, tmp_path):
    state = {}
    _verdict(db, "IDENTICAL", "2026-11-07T08:00:00Z")
    O.watch_verdict_flip(ctx(db, tmp_path, state=state))
    _verdict(db, "DIFFERENCES", "2026-11-07T09:00:00Z")
    ran = lambda since: [{"account_id": 3, "job_name": "migrate", "event": "finished",  # noqa: E731
                          "at": "2026-11-07T08:30:00Z"}]
    assert O.watch_verdict_flip(ctx(db, tmp_path, state=state, run_events=ran)) == []


def test_verdict_flip_explained_by_a_modified_time_repair_is_dropped(db, tmp_path):
    """l3novo account 5, 24 Nov 2026: a One-to-one run checked t11 (DIFFERENCES), repair.fix_modified_times checked
    it a second later, the re-check read IDENTICAL -- and the flip stayed open for four days."""
    state = {}
    _verdict(db, "DIFFERENCES", "2026-11-07T09:00:05Z")
    O.watch_verdict_flip(ctx(db, tmp_path, state=state))
    _verdict(db, "IDENTICAL", "2026-11-07T09:01:58Z")
    assert len(O.watch_verdict_flip(ctx(db, tmp_path, state=state, run_events=lambda since: []))) == 1
    db.record_mtime_check(SRC_USER, "2026-11-07T09:00:06Z")      # on the record now: the next sweep drops it
    assert O.watch_verdict_flip(ctx(db, tmp_path, state=state, run_events=lambda since: [])) == []


def test_verdict_flip_whose_check_was_cleared_is_dropped(db, tmp_path):
    """A target reset clears the user's verdicts: a flip kept "until checked again" would then stay open forever."""
    state = {}
    _verdict(db, "IDENTICAL", "2026-11-07T08:00:00Z")
    O.watch_verdict_flip(ctx(db, tmp_path, state=state))
    _verdict(db, "DIFFERENCES", "2026-11-07T09:00:00Z")
    assert len(O.watch_verdict_flip(ctx(db, tmp_path, state=state, run_events=lambda since: []))) == 1
    with db.write() as c:
        c.execute("DELETE FROM user_verification")
    assert O.watch_verdict_flip(ctx(db, tmp_path, state=state, run_events=lambda since: [])) == []


# -- failures nobody has named --------------------------------------------------------------------------
def test_unclassified_failures_are_found_known_ones_are_not(db, tmp_path):
    db.log_audit(SRC_USER, "i1", "file", "FAILED", "a brand-new way to fail 77")
    db.log_audit(SRC_USER, "i2", "file", "FAILED", "a brand-new way to fail 78")
    db.log_audit(SRC_USER, "i3", "message", "FAILED", "held: this user's Drive did not migrate")
    with db.write() as c:
        c.execute("UPDATE audit_log SET timestamp=?", (iso(NOW - timedelta(hours=1)),))
    [f] = O.watch_unclassified(ctx(db, tmp_path))
    assert f["title"].startswith("2 failure(s)")


def test_unclassified_ignores_failures_older_than_a_day(db, tmp_path):
    db.log_audit(SRC_USER, "i1", "file", "FAILED", "a brand-new way to fail")
    with db.write() as c:
        c.execute("UPDATE audit_log SET timestamp=?", (iso(NOW - timedelta(days=2)),))
    assert O.watch_unclassified(ctx(db, tmp_path)) == []


# -- the source changed under a run ---------------------------------------------------------------------
def test_source_changed_is_found(db, tmp_path):
    db.log_audit(SRC_USER, "f1", "file", "SOURCE_CHANGED", "added during the pass: Copy of Form")
    with db.write() as c:
        c.execute("UPDATE audit_log SET timestamp=?", (iso(NOW - timedelta(minutes=5)),))
    [f] = O.watch_source_changed(ctx(db, tmp_path))
    assert "Copy of Form" in f["summary"]


# -- a box with no idle gap ----------------------------------------------------------------------------
def _ev(job, event, at, pid=1):
    return {"account_id": 3, "job_name": job, "event": event, "pid": pid, "at": iso(at)}


def test_box_busy_when_jobs_overlap_for_hours(db, tmp_path):
    evs = [_ev("verify", "started", NOW - timedelta(hours=5), 1), _ev("verify", "finished", NOW - timedelta(hours=1), 1),
           _ev("repair", "started", NOW - timedelta(hours=2), 2)]
    c = ctx(db, tmp_path, run_events=lambda since: evs, active_jobs=lambda: [{"account_id": 3, "job_name": "repair"}])
    assert [f["kind"] for f in O.watch_box_busy(c)] == ["watch_box_busy"]


def test_box_not_busy_with_a_gap(db, tmp_path):
    evs = [_ev("verify", "started", NOW - timedelta(hours=5), 1), _ev("verify", "finished", NOW - timedelta(hours=2), 1),
           _ev("repair", "started", NOW - timedelta(hours=1), 2)]
    c = ctx(db, tmp_path, run_events=lambda since: evs, active_jobs=lambda: [{"account_id": 3, "job_name": "repair"}])
    assert O.watch_box_busy(c) == []


# -- a tenant no longer ready --------------------------------------------------------------------------
def test_tenant_not_ready_is_found_and_asked_at_most_hourly(db, tmp_path):
    calls = []

    def readiness(aid, side):
        calls.append(side)
        return {"ready": side == "source", "checks": [{"name": "drive scope", "ok": side == "source",
                                                        "detail": "unauthorized_client"}]}
    state = {}
    active = lambda: [{"account_id": 3, "job_name": "verify"}]  # noqa: E731
    [f] = O.watch_tenant_ready(ctx(db, tmp_path, readiness=readiness, state=state, active_jobs=active))
    assert f["key"] == "target" and "unauthorized_client" in f["summary"]
    O.watch_tenant_ready(ctx(db, tmp_path, readiness=readiness, state=state, active_jobs=active,
                             now=NOW + timedelta(minutes=10)))
    assert calls == ["source", "target"]                                 # cached, not asked again


def test_unknown_readiness_is_not_a_finding(db, tmp_path):
    r = lambda aid, side: {"ready": None, "checks": [{"name": "x", "ok": None}]}  # noqa: E731
    assert O.watch_tenant_ready(ctx(db, tmp_path, readiness=r, active_jobs=lambda: [{"account_id": 3}])) == []


# -- Google's own incidents ----------------------------------------------------------------------------
def test_open_google_incident_on_a_used_product_is_found(db, tmp_path):
    feed = [{"id": "g1", "begin": "x", "affected_products": [{"title": "Google Drive"}]},
            {"id": "g2", "begin": "x", "end": "y", "affected_products": [{"title": "Gmail"}]},
            {"id": "g3", "begin": "x", "affected_products": [{"title": "Google Meet"}]}]
    assert [f["key"] for f in O.watch_google_status(ctx(db, tmp_path, fetch_status=lambda: feed))] == ["g1"]


# -- one account naming another's domain ----------------------------------------------------------------
ACCOUNTS = [{"id": 3, "source_domain": "s.example", "target_domain": "t.example"},
            {"id": 2, "source_domain": "gorkhatweed.com", "target_domain": "new.gorkhatweed.com"}]


def test_isolation_finds_another_accounts_domain_in_logs(db, tmp_path):
    _job_log(tmp_path, "verify: something about bob@gorkhatweed.com\n")
    [f] = O.watch_isolation(ctx(db, tmp_path, accounts=ACCOUNTS))
    assert f["account_id"] == 3 and "gorkhatweed.com" in f["key"]


def test_isolation_bounded_match_and_own_domains_are_fine(db, tmp_path):
    _job_log(tmp_path, "verify: a@s.example -> a@t.example; see notgorkhatweed.community\n")
    assert O.watch_isolation(ctx(db, tmp_path, accounts=ACCOUNTS)) == []


def test_a_shared_source_domain_is_not_a_leak(db, tmp_path):
    accounts = [ACCOUNTS[0], {"id": 9, "source_domain": "s.example", "target_domain": "other.example"}]
    _job_log(tmp_path, "verify: a@s.example\n")
    assert O.watch_isolation(ctx(db, tmp_path, accounts=accounts)) == []


# -- the sweep ----------------------------------------------------------------------------------------
def test_sweep_opens_what_holds_and_closes_only_what_a_run_check_no_longer_finds(db, tmp_path):
    opened, resolved = [], []
    holds = {"on": True}

    def check_a(c):
        return [O.finding("check_a", 3, "k", "t", "s")] if holds["on"] else []

    def check_b(c):
        raise RuntimeError("could not read")

    incidents = [{"id": 10, "kind": "check_a", "fingerprint": "oversight:check_a:3:k"},
                 {"id": 11, "kind": "check_b", "fingerprint": "oversight:check_b:3:k"},
                 {"id": 12, "kind": "crashed", "fingerprint": "crashed:3:verify"}]
    kw = dict(open_incident=lambda **k: opened.append(k["fingerprint"]),
              open_incidents=lambda: incidents, resolve=lambda i, why: resolved.append(i),
              checks=(check_a, check_b))
    r = O.sweep(ctx(db, tmp_path), **kw)
    assert opened == ["oversight:check_a:3:k"] and resolved == [] and "check_b" in r["failed"]
    holds["on"] = False
    O.sweep(ctx(db, tmp_path), **kw)
    assert resolved == [10]          # check_b never ran, so 11 stays; 12 is not ours


def test_a_readiness_check_that_could_not_decide_keeps_the_last_definite_answer(db, tmp_path):
    """8 Nov 2026: during an outage account 2's checks came back unknown, read as ready, closed its incidents,
    and an hour later they reopened. Unknown is not evidence."""
    answers = iter([{"ready": False, "checks": [{"name": "delegation", "ok": False, "detail": "18 of 18 refused"}]},
                    {"ready": False, "checks": [{"name": "delegation", "ok": None, "detail": "unreachable"}]},
                    {"ready": True, "checks": [{"name": "delegation", "ok": True}]}])
    state = {}
    active = lambda: [{"account_id": 3}]  # noqa: E731
    later = lambda m: NOW + timedelta(minutes=m)  # noqa: E731
    kw = dict(readiness=lambda aid, side: next(answers), state=state, active_jobs=active)
    accounts = [{"id": 3, "source_domain": "s.example"}]
    assert len(O.watch_tenant_ready(ctx(db, tmp_path, accounts=accounts, **kw))) == 1
    assert len(O.watch_tenant_ready(ctx(db, tmp_path, accounts=accounts, now=later(61), **kw))) == 1   # unknown: still not ready
    assert O.watch_tenant_ready(ctx(db, tmp_path, accounts=accounts, now=later(122), **kw)) == []    # definite: ready


def test_a_service_that_nobody_there_has_any_more_is_an_answer(db, tmp_path):
    """infinexcreation.com, 2 Jan 2027: "is not ready any more" would have stayed open for good. The runs go on with the rest and say
    themselves what is gone (people_left.say_what_is_not_there)."""
    gone, unread = {"name": "service: Calendar", "ok": None, "none": True}, {"name": "service: Gmail", "ok": None, "detail": "503"}
    answers = iter([[{"name": "service: Calendar", "ok": False, "detail": "no licence there"}], [gone, unread], [gone, {"name": "key", "ok": True}]])
    kw = dict(readiness=lambda aid, side: {"ready": False, "checks": next(answers)}, state={}, active_jobs=lambda: [{"account_id": 3}],
              accounts=[{"id": 3, "source_domain": "s.example"}])
    assert [len(O.watch_tenant_ready(ctx(db, tmp_path, now=NOW + timedelta(minutes=m), **kw))) for m in (0, 61, 122)] == [1, 1, 0]


# -- the migration's own heartbeat (progress.py) -------------------------------------------------------
def _migrate_log(tmp_path, lines):
    d = tmp_path / "jobs" / "3"
    d.mkdir(parents=True, exist_ok=True)
    (d / "migrate.log").write_text("".join(lines))


def _beat(minute, rate, user="ward12@s.example", stalled=30):
    import progress
    with progress.at_work(user):
        progress.tick(user, "drive", now=0)
        line = progress.heartbeat_lines({"driveTargetRate": rate}, now=stalled)[0]
    return f"2026-11-09 11:{minute:02d}:00,000 INFO    [heartbeat] migrate: {line}\n"


def test_a_limiter_held_low_for_ten_minutes_is_an_incident(db, tmp_path):
    """Account 3, 9 Nov 2026: 6.49/s held the whole run for hours, and nothing said so."""
    _migrate_log(tmp_path, [_beat(m, 6.49) for m in range(0, 12)])
    c = ctx(db, tmp_path, active_jobs=lambda: [{"account_id": 3, "job_name": "migrate"}])
    [f] = O.watch_limiter_low(c)
    assert f["kind"] == "watch_limiter_low" and "driveTargetRate" in f["title"] and f["severity"] == "error"


def test_a_short_dip_or_a_healthy_rate_is_not(db, tmp_path):
    c = ctx(db, tmp_path, active_jobs=lambda: [{"account_id": 3, "job_name": "migrate"}])
    _migrate_log(tmp_path, [_beat(m, 6.0) for m in range(0, 4)])                  # 3 minutes
    assert O.watch_limiter_low(c) == []
    _migrate_log(tmp_path, [_beat(m, 280.0) for m in range(0, 12)])
    assert O.watch_limiter_low(c) == []


def test_a_migrating_user_with_no_progress_is_caught_by_the_existing_stall_check(db, tmp_path):
    """The migration logs heartbeats in the verify check's shape, so watch_slow_file covers it."""
    _migrate_log(tmp_path, [_beat(0, 280.0, stalled=700)])
    c = ctx(db, tmp_path, active_jobs=lambda: [{"account_id": 3, "job_name": "migrate"}])
    [f] = O.watch_slow_file(c)
    assert "no progress for 700s on ward12@s.example" in f["title"]


def test_who_is_through_is_not_called_stuck_while_the_next_pass_runs():
    """8 Dec 2026, notices 730, 763 and 768: a line about somebody whose Drive was done went on counting during the mail pass,
    because a repair had counted something for them afterwards. Nor is anybody stuck as whom a shared drive was read."""
    import progress
    lines = lambda: [s["user"] for s in progress.snapshot()]  # noqa: E731
    with progress.at_work("ann@old.example"), progress.at_work("ann@old.example"):      # two shared drives read as one person
        progress.tick("ann@old.example", "drive", 3)
        progress.tick("ben@old.example", "drive", 1)      # a repair after Ben's pass
        assert lines() == ["ann@old.example"]
    assert lines() == []
    progress.tick("ann@old.example", "drive")
    assert lines() == []


# -- faults a run survives: fallbacks and dropped settings ---------------------------------------------
def _audit(db, item, kind, status, detail, minutes_ago=2):
    at = (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with db.write() as c:
        c.execute("INSERT INTO audit_log (source_user, item_id, item_type, status, error_message, timestamp) "
                  "VALUES (?,?,?,?,?,?)", ("u@s.example", item, kind, status, detail, at))


def test_a_burst_of_fallbacks_is_an_incident_naming_the_cause(db, tmp_path):
    """9 Nov 2026: a sweep emptied the staging drives and copies fell back for minutes, silently."""
    for i in range(8):
        _audit(db, f"f{i}", "transfer_route", "SUCCESS", "{}")
        _audit(db, f"f{i}", "fallback", "FALLBACK", f"server_side -> download_upload: HTTP 404 File not found: 0AHFQbIBH5enCUk9PV{i}")
    for i in range(8, 100):
        _audit(db, f"f{i}", "transfer_route", "SUCCESS", "{}")
    [f] = O.watch_fallbacks(ctx(db, tmp_path))
    assert f["key"] == "rate" and "8 of 100 files" in f["title"] and "8 x server_side -> download_upload: HTTP 404" in f["summary"]


def test_a_few_fallbacks_in_many_copies_or_old_ones_are_not(db, tmp_path):
    for i in range(3):
        _audit(db, f"f{i}", "fallback", "FALLBACK", "x")
    for i in range(6):
        _audit(db, f"g{i}", "fallback", "FALLBACK", "x", minutes_ago=30)          # outside the window
    assert O.watch_fallbacks(ctx(db, tmp_path)) == []


def test_native_rebuild_alert_does_not_invent_a_broken_or_streamed_route(db, tmp_path):
    """Forms have no export mapping; native API rebuilds need feature checks, not a retry."""
    for i in range(8):
        _audit(db, f"f{i}", "transfer_route", "SUCCESS", '{"method":"native_api"}')
        _audit(db, f"f{i}", "fallback", "FALLBACK",
               "download_upload -> native_api: SKIPPED_UNEXPORTABLE: no export mapping")
    [f] = O.watch_fallbacks(ctx(db, tmp_path))
    assert "native_api" in f["summary"]
    assert "rebuild" in f["summary"] and "feature" in f["summary"]
    assert "first route is broken" not in f["summary"]
    assert "sends the bytes through this box" not in f["summary"]


def test_fallback_alert_uses_only_the_same_users_route_and_holds_unknowns(db, tmp_path):
    for i in range(8):
        _audit(db, f"f{i}", "fallback", "FALLBACK", "download_upload -> native_api: ")
        with db.write() as c:
            c.execute("INSERT INTO audit_log(source_user,item_id,item_type,status,error_message,timestamp) "
                      "VALUES(?,?,?,?,?,?)", ("different@s.example", f"f{i}", "transfer_route", "SUCCESS",
                                              '{"method":"download_upload"}', iso(NOW)))
    [f] = O.watch_fallbacks(ctx(db, tmp_path))
    assert "8 unknown" in f["summary"]
    assert "sends the bytes through this box" not in f["summary"]


def test_a_newer_primary_success_cannot_relabel_an_old_fallback(db, tmp_path):
    for i in range(8):
        _audit(db, f"f{i}", "fallback", "FALLBACK", "server_side -> native_api: HTTP 403")
        _audit(db, f"f{i}", "transfer_route", "SUCCESS", '{"method":"download_upload"}', minutes_ago=0)
    [f] = O.watch_fallbacks(ctx(db, tmp_path))
    assert "8 unknown" in f["summary"]
    assert "sends the bytes through this box" not in f["summary"]


def test_a_recorded_streamed_fallback_keeps_its_cost_and_cause(db, tmp_path):
    for i in range(8):
        _audit(db, f"f{i}", "transfer_route", "SUCCESS", '{"method":"download_upload"}')
        _audit(db, f"f{i}", "fallback", "FALLBACK", "server_side -> download_upload: HTTP 404")
    [f] = O.watch_fallbacks(ctx(db, tmp_path))
    assert "8 download_upload" in f["summary"] and "sends the bytes through this box" in f["summary"]
    assert "HTTP 404" in f["summary"]


def test_a_dropped_setting_is_named(db, tmp_path):
    _audit(db, "f1", "carried", "CARRIED_DROPPED", "writersCanShare,appProperties: HTTP 403 teamDrivesSharingRestrictionNotAllowed")
    [f] = O.watch_fallbacks(ctx(db, tmp_path))
    assert f["key"] == "carried" and "writersCanShare" in f["title"] and "appProperties" in f["title"]


# -- warnings that keep coming back (plan item 6) -----------------------------------------------------
def test_a_warning_on_two_days_still_happening_is_recurring(db, tmp_path):
    """The Apps Script comment 404: 3 Nov and again 9 Nov, noticed only by a person reading logs."""
    w = ("{d} 06:28:00,030 WARNING [drive-it.department_3] drive_engine: [it.department@s.example] comment thread "
         "remains unresolved on 1I_T6ETrmaui5UNVMN9qRuVNQ1o0LX-n0tLSv9nsN_cHSLWwmON: HTTP 404 (notFound)\n")
    _migrate_log(tmp_path, [w.format(d="2026-11-03"), w.format(d="2026-11-07"),
                            "2026-11-07 06:00:00,000 WARNING [x] resilience: Google refused drive.files.copy: HTTP 403 userRateLimitExceeded\n",
                            "2026-11-03 06:00:00,000 WARNING [x] resilience: Google refused drive.files.copy: HTTP 403 userRateLimitExceeded\n"])
    [f] = O.watch_recurring(ctx(db, tmp_path))
    assert f["title"].startswith("1 warning(s)") and "comment thread remains unresolved" in f["summary"]
    # Google's library says it to every question about somebody without a calendar; the run has its own line for it (lesson 329)
    none = '{d} 06:28:00,030 WARNING [MainThread    ] googleapiclient.http: Encountered 403 Forbidden with reason "{why}"\n'
    _migrate_log(tmp_path, [none.format(d=d, why="notACalendarUser") for d in ("2026-11-06", "2026-11-07")])
    assert O.watch_recurring(ctx(db, tmp_path)) == []
    _migrate_log(tmp_path, [none.format(d=d, why="forbidden") for d in ("2026-11-06", "2026-11-07")])
    assert len(O.watch_recurring(ctx(db, tmp_path))) == 1


def test_one_day_or_long_gone_is_not(db, tmp_path):
    w = "{d} 06:28:00,030 WARNING [x] drive_engine: [a@s.example] something odd 12345\n"
    _migrate_log(tmp_path, [w.format(d="2026-11-07"), w.format(d="2026-11-07")])
    assert O.watch_recurring(ctx(db, tmp_path)) == []
    _migrate_log(tmp_path, [w.format(d="2026-10-01"), w.format(d="2026-10-02")])     # not seen lately
    assert O.watch_recurring(ctx(db, tmp_path)) == []


def test_a_finding_the_repair_handed_to_a_person_is_not_a_loop(db, tmp_path):
    """dharan, 28 Nov 2026: every hourly repair ended NEEDS_ATTENTION (an outside owner must share the original), and
    the watcher still read 13 users as "not converging"."""
    verification_repairs.ensure(db)
    with db.write() as c:
        c.execute("INSERT INTO verification_repair_queue(source_user,service,finding_key,category,item_id,state,"
                  "detail,first_seen,last_seen,issue) VALUES(?,?,?,?,?,?,?,?,?,?)",
                  (SRC_USER, "drive", "k1", "differences", "f1", "NEEDS_ATTENTION", "{}", "2026-11-01T00:00:00Z",
                   "2026-11-07T00:00:00Z", "drive.external_copy"))
        for i in range(4):
            c.execute("INSERT INTO verification_repairs VALUES(?,?,?,?,?,?,?)",
                      (SRC_USER, f"fp{i}", "NEEDS_ATTENTION", None, "x", f"2026-11-0{i + 2}T01:00:00Z", ""))
    assert O.watch_repair_loop(ctx(db, tmp_path)) == []
    with db.write() as c:      # the same finding queued again for a repair that has not run: counted
        c.execute("UPDATE verification_repair_queue SET state='QUEUED'")
    [f] = O.watch_repair_loop(ctx(db, tmp_path))
    assert f["key"] == SRC_USER


def test_a_finished_users_stale_heartbeat_is_not_a_stall(db, tmp_path):
    """8 Dec 2026 (#763, #768): info@ finished at 11:28 but its drive entry, begun 11:09, kept printing 'no progress'."""
    _job_log(tmp_path, "2026-12-08 11:28:28,575 INFO [info] migrate: [info@a.example] finished in 492.5s: {}\n"
                       "2026-12-08 11:40:34,729 INFO [heartbeat] migrate: heartbeat info@a.example | service=drive | "
                       "items=200 | serviceElapsed=1858s | noItemProgress=1823s\n"
                       "2026-12-08 11:40:34,730 INFO [heartbeat] migrate: heartbeat p1@a.example | service=drive | "
                       "items=5 | serviceElapsed=900s | noItemProgress=700s\n")
    c = ctx(db, tmp_path, active_jobs=lambda: [{"account_id": 3, "job_name": "verify"}])
    [f] = O.watch_slow_file(c)
    assert "p1@a.example" in f["title"]


def test_a_deploy_between_two_checks_explains_a_verdict_flip(tmp_path):
    """The empty-mailbox fix moved verdicts on deploy; each read as an unstable comparer (a. -> b., 9 Dec 2026)."""
    import json as _json
    import oversight
    log = tmp_path / "deploys.jsonl"
    log.write_text(_json.dumps({"at": "2026-12-09T05:18:08Z", "commit": "x"}) + "\n" + "not json\n")
    assert oversight._deploy_between("2026-12-08T23:29:31Z", "2026-12-09T05:58:15Z", str(log))
    assert not oversight._deploy_between("2026-12-09T06:00:00Z", "2026-12-09T07:00:00Z", str(log))
    assert not oversight._deploy_between("2026-12-08T00:00:00Z", "2026-12-09T00:00:00Z", str(tmp_path / "none"))


def test_a_write_for_the_user_in_between_explains_a_verdict_flip(db, tmp_path):
    """a. -> b., 13-14 Dec 2026: the repair dispatcher copied t11's mail and a purge deleted p083's duplicate; both read
    as 'no recorded intervening run' (#840, #841, #853)."""
    state = {}
    _verdict(db, "DIFFERENCES", "2026-11-07T08:00:00Z")
    O.watch_verdict_flip(ctx(db, tmp_path, state=state))
    db.log_audit(SRC_USER, "m1", "dms_duplicate", "DELETED", "the DMS's second copy")
    with db.write() as c:
        c.execute("UPDATE audit_log SET timestamp='2026-11-07T08:30:00Z'")
    _verdict(db, "IDENTICAL", "2026-11-07T09:00:00Z")
    assert O.watch_verdict_flip(ctx(db, tmp_path, state=state, run_events=lambda since: [])) == []


def test_a_compact_deploy_time_counts(tmp_path):
    import json
    import oversight
    log = tmp_path / "deploys.jsonl"
    log.write_text(json.dumps({"at": "20261214T040637Z", "commit": "d995e3a"}) + "\n")
    assert oversight._deploy_between("2026-12-14T04:00:00Z", "2026-12-14T05:00:00Z", str(log))


def test_paused_repairs_are_not_a_loop(db, tmp_path):
    """designz, 24 Dec 2026: repairs paused after the migration finished; the watch still reopened 951/952."""
    test_repair_loop_found_after_three_runs_not_before(db, tmp_path)
    for enabled, found in ((0, 0), (1, 1)):     # the row pause()/enable() write, without ensure()'s re-classifying
        with db.write() as c:
            c.execute("INSERT OR REPLACE INTO verification_repair_policy VALUES(1,?)", (enabled,))
        assert len(O.watch_repair_loop(ctx(db, tmp_path))) == found


def test_an_approved_account_is_not_asked_whether_it_is_ready(db, tmp_path):
    """A finished, signed-off pair stops answering on purpose (gorkhatweed after its domain switch)."""
    kw = dict(readiness=lambda aid, side: {"ready": False, "checks": [{"name": "delegation", "ok": False, "detail": "gone"}]},
              state={}, active_jobs=lambda: [{"account_id": 3}])
    assert len(O.watch_tenant_ready(ctx(db, tmp_path, accounts=[{"id": 3, "source_domain": "s.example"}], **kw))) == 1
    assert O.watch_tenant_ready(ctx(db, tmp_path, accounts=[{"id": 3, "source_domain": "s.example",
                                                            "approved_at": "2026-12-25T00:00:00Z"}], **kw)) == []


# -- people's own sign-ins, where the old Workspace has no administrator (lesson 274) -----------------------------------
def _person(name, signed=True, again=False, status="DONE"):
    return {"user": f"{name}@s.example", "signedIn": signed, "again": again, "status": status,
            "link": f"https://b.example/api/v2/signin?account=3&u={name}", "why": "invalid_grant" if again else None}


def _signins(db, tmp_path, people, **kw):
    return O.watch_signins(ctx(db, tmp_path, signins=lambda aid, ask: {"people": people}, **kw))


def test_whose_sign_in_ended_is_named_with_the_link_to_send(db, tmp_path):
    """Lesson 45: the page said so to whoever looked at it, and nobody was told."""
    [f] = _signins(db, tmp_path, [_person("ann", signed=False, again=True), _person("bob"), _person("cat", signed=False)])
    assert f["title"] == "ann@s.example has to sign in again" and "signin?account=3&u=ann " in f["summary"]
    assert "goes on with them by itself" in f["summary"]


def test_everybodys_sign_in_ended_is_one_notice(db, tmp_path):
    people = [_person(who, signed=False, again=True) for who in ("ann", "bob", "cat")]
    [f] = _signins(db, tmp_path, people)
    assert f["key"] == "nobody" and f["severity"] == "error" and "Google refuses all 3 (invalid_grant)" in f["summary"]


def test_who_signs_in_after_the_start_is_said_and_waits_for_a_word(db, tmp_path):
    late = [_person("cat", status=None), _person("dan", status=None)]
    assert _signins(db, tmp_path, [_person("ann", status="PENDING"), *late]) == []      # before the start the page has them all
    [f] = _signins(db, tmp_path, [_person("ann"), *late])
    assert f["title"] == "2 signed in after the start and wait for your word"
    assert "cat@s.example, dan@s.example" in f["summary"] and "takes a licence" in f["summary"]
    assert _signins(db, tmp_path, [_person("ann"), *late[:1]])[0]["key"] != f["key"]     # another name is another notice


def test_google_is_asked_about_the_sign_ins_once_an_hour(db, tmp_path):
    asked, state = [], {}
    signins = lambda aid, ask: asked.append(ask) or {"people": [_person("ann")]}  # noqa: E731
    for minutes in (0, 10, 50, 61, 70):
        O.watch_signins(ctx(db, tmp_path, signins=signins, state=state, now=NOW + timedelta(minutes=minutes)))
    assert asked == [True, False, False, True, False]


def test_a_finished_migration_and_one_with_an_administrator_have_no_sign_ins_to_watch(db, tmp_path):
    done = [{"id": 3, "source_domain": "s.example", "approved_at": "2026-12-25T00:00:00Z"}]
    assert _signins(db, tmp_path, [_person("ann", signed=False, again=True)], accounts=done) == []
    assert O.watch_signins(ctx(db, tmp_path, signins=lambda aid, ask: None)) == [] == O.watch_signins(ctx(db, tmp_path))


def test_nobody_signed_in_yet_is_no_tenant_that_stopped_being_ready(db, tmp_path):
    def readiness(aid, side):
        return {"ready": False, "checks": [{"name": "sign-ins", "ok": False, "detail": "nobody has signed in yet"}]}
    assert O.watch_tenant_ready(ctx(db, tmp_path, readiness=readiness, active_jobs=lambda: [{"account_id": 3}])) == []


def test_who_signed_in_is_read_from_what_is_kept(db, tmp_path, monkeypatch):
    """The live reading: an administrator's migration has none; the others' people come with their link and Google's words."""
    import oauth_store
    import user_signin
    from types import SimpleNamespace
    st = SimpleNamespace(source_auth="user", user_token_dir=str(tmp_path / "t"), db_path=str(tmp_path / "none.db"), account_id=3)
    monkeypatch.setattr("config.Settings", lambda account_id: st)
    switched = {"at": None}      # its domain switch, if any
    monkeypatch.setattr("cutover.switch", lambda account_id: switched["at"])
    monkeypatch.setenv("BITPORT_SIGNIN_ORIGIN", "https://b.example")
    oauth_store.save_user(st.user_token_dir, "ann@s.example", {"refresh_token": "a", "obtained": "2026-11-01"})
    monkeypatch.setattr(user_signin, "tried", lambda s: oauth_store.set_aside(s.user_token_dir, "ann@s.example", True) or {
        "ann@s.example": (user_signin.AGAIN, "invalid_grant")})
    assert [p["again"] for p in O.signins_of(3, False)["people"]] == [False]
    [ann] = O.signins_of(3, True)["people"]
    assert ann == {"user": "ann@s.example", "signedIn": False, "again": True, "since": None, "status": None,
                   "link": "https://b.example/api/v2/signin?account=3&u=ann%40s.example", "why": "invalid_grant"}
    assert O.signins_of(3, True)["switched"] is False
    switched["at"] = {"appliedAt": "2026-12-17T15:40:00.000Z"}      # the domain has moved and the old accounts are closed (lesson 283)
    assert O.signins_of(3, True) is None
    monkeypatch.setattr(user_signin, "over", lambda s: False)       # moved, and somebody can still be read there
    assert O.signins_of(3, True)["switched"] is True
    st.source_auth = "admin"
    assert O.signins_of(3, True) is None
