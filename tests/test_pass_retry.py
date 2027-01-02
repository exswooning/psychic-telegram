"""End-of-pass retry by class: transient retried, quota waited for, explained left, unexplained held."""
import os

import pytest
from types import SimpleNamespace

import db as dbmod
import pass_retry as P

BACKEND = "HttpError 503 backendError: Authentication backend unavailable"
QUOTA = "HttpError 403 Quota exceeded for quota metric"
EXPLAINED = "Bad Request: no Google accounts associated with these email addresses"
MYSTERY = "HttpError 418 the teapot refused a thing nobody has seen"


def _db(tmp_path, rows):
    d = dbmod.MigrationDB(str(tmp_path / "m.db"))
    for i, (user, kind, text) in enumerate(rows):
        d.conn.execute("INSERT OR IGNORE INTO identity_map(source_email,target_email) VALUES(?,?)",
                       (user, user.replace("@s", "@t")))
        d.log_audit(user, f"item{i}", kind, "FAILED", text)
    d.conn.commit()
    return d


def _settings():
    return SimpleNamespace(dry_run=False, auto_repair=True, account_id=9, first_pass_acceptance=True,
                           verify_on_complete=True, tally_on_complete=True)


def _pass(*users):
    return [{"source": u, "target": u.replace("@s", "@t"), "status": "DONE"} for u in users]


def test_each_failure_lands_in_its_own_class():
    assert P.classify("file", BACKEND) == "transient"
    assert P.classify("acl", QUOTA) == "quota"
    assert P.classify("acl", EXPLAINED) == "explained"
    assert P.classify("file", "File not found") == "explained"          # known_issues.RUN_KINDS: run.resource_key
    assert P.classify("file", "exhausted 5 tries: HTTP 500 internalError") == "transient"   # known_issues run.backend_500
    assert P.classify("drive", "ID coverage is incomplete") == "transient"
    assert P.classify("file", MYSTERY) == "unexplained"


def test_a_transient_failure_is_retried_and_cleared(tmp_path, monkeypatch):
    d = _db(tmp_path, [("a@s", "file", BACKEND)])
    calls = []

    def migrate_user(auth, db, st, src, tgt, services, delta, delta_days):
        calls.append((src, tgt, set(services), st.first_pass_acceptance))
        db.log_audit(src, "item0", "file", "SUCCESS", None)         # the retry worked
    done = P.end_of_pass(d, None, _settings(), {"drive"}, _pass("a@s"), migrate_user, wait=lambda *a: None)
    assert calls == [("a@s", "a@t", {"drive"}, False)] and done["rounds"] == 1 and done["left"] == {}


def test_quota_waits_before_the_retry(tmp_path):
    d = _db(tmp_path, [("a@s", "acl", QUOTA)])
    order = []

    def migrate_user(auth, db, st, src, *a, **k):
        order.append("retry")
        db.log_audit(src, "item0", "acl", "SUCCESS", None)
    P.end_of_pass(d, None, _settings(), {"drive"}, _pass("a@s"), migrate_user, wait=lambda *a: order.append("wait"))
    assert order == ["wait", "retry"]


def test_explained_is_left_and_unexplained_is_held_with_an_incident(tmp_path, monkeypatch):
    d = _db(tmp_path, [("a@s", "acl", EXPLAINED), ("b@s", "file", MYSTERY)])
    monkeypatch.setenv("DRIVE_FAILED_USERS", "")
    seen = []
    monkeypatch.setattr(P, "_incident", lambda settings, kind, title, summary, fp: seen.append((kind, fp)))
    done = P.end_of_pass(d, None, _settings(), {"drive"}, _pass("a@s", "b@s"),
                         lambda *a, **k: seen.append("RETRIED"), wait=lambda *a: None)
    assert done["held"] == ["b@s"] and os.environ["DRIVE_FAILED_USERS"] == "b@s"
    assert "RETRIED" not in seen and seen[0][0] == "pass_unexplained"
    assert done["left"] == {"explained": 1, "unexplained": 1}


def test_two_rounds_without_progress_stop_and_report(tmp_path, monkeypatch):
    d = _db(tmp_path, [("a@s", "file", BACKEND)])
    calls, incidents = [], []
    monkeypatch.setattr(P, "_incident", lambda settings, kind, *a: incidents.append(kind))
    done = P.end_of_pass(d, None, _settings(), {"drive"}, _pass("a@s"),
                         lambda *a, **k: calls.append(1), wait=lambda *a: None)       # the retry changes nothing
    assert len(calls) == 2 and done["stalled"] and incidents == ["pass_retry_stalled"]


def test_a_dry_run_and_a_stop_do_nothing(tmp_path):
    d = _db(tmp_path, [("a@s", "file", BACKEND)])
    boom = lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not retry"))      # noqa: E731
    s = _settings()
    s.dry_run = True
    P.end_of_pass(d, None, s, {"drive"}, _pass("a@s"), boom)
    P.end_of_pass(d, None, _settings(), {"drive"}, _pass("a@s"), boom, stop=lambda: True)


def test_a_comment_the_reread_fixes_holds_nobody(tmp_path, monkeypatch):
    """t20, a. -> b., 7 Dec 2026: 44 comment reads failed on 2 Dec; a re-walk skips the mapped file, so only repair's re-read
    can retry them -- and it ran after the hold, never before it."""
    import repair
    d = _db(tmp_path, [("a@s", "comment", "HTTP 403 \"Forbidden\" 'reason': 'forbidden'")])
    monkeypatch.setenv("DRIVE_FAILED_USERS", "")
    monkeypatch.setattr(P, "_incident", lambda *a: pytest.fail("no incident"))

    def reread(auth, db, settings, apply=False):
        db.log_audit("a@s", "item0", "comment", "SUCCESS", "read again by repair")
        return {"candidates": 1, "fixed": 1, "errors": []}
    monkeypatch.setattr(repair, "retry_unreadable_reads", reread)
    done = P.end_of_pass(d, None, _settings(), {"drive"}, _pass("a@s"), lambda *a, **k: None, wait=lambda *a: None)
    assert done["held"] == [] and os.environ["DRIVE_FAILED_USERS"] == ""
    assert done["reread"]["fixed"] == 1


def test_a_whole_service_failing_for_a_user_is_seen_and_retried(tmp_path):
    """7 Dec 2026: a 3-minute outage filed 17 users under item type 'gmail', 72 more as 'Mail link scan blocked' (the
    cause in their FAILED_SPLIT rows), one Keep 429: pass_retry read only message/label/draft, so none was retried."""
    d = _db(tmp_path, [("a@s", "gmail", "exhausted 6 retries on TimeoutError: [Errno 110] Connection timed out"),
                       ("b@s", "gmail", "Mail link scan blocked on 6 messages; DMS not ready"),
                       ("c@s", "gmail", "Mail link scan blocked on 2 messages; DMS not ready"),
                       ("d@s", "keep", "exhausted 6 retries on HTTP 429 (RESOURCE_EXHAUSTED): keep")])
    d.log_audit("b@s", "m1", "message", "FAILED_SPLIT", "Pre-delivery link scan: exhausted 6 retries on TimeoutError: [Errno 110] Connection timed out")
    d.log_audit("c@s", "m2", "message", "FAILED_SPLIT", "Ambiguous destination Message-ID; split delivery blocked")
    f = P.failures(d, ["a@s", "b@s", "c@s", "d@s"], {"gmail", "keep"})
    assert sorted(u for u, _ in f["transient"]) == ["a@s", "b@s"]
    assert [u for u, _ in f["quota"]] == ["d@s"]
    assert [u for u, _ in f["explained"]] == ["c@s"] and not f["unexplained"]      # an ambiguous id is a person's call: no loop, no hold


def test_the_retry_runs_several_users_at_once(tmp_path):
    d = _db(tmp_path, [(f"u{i}@s", "gmail", "TimeoutError: [Errno 110] Connection timed out") for i in range(6)])
    import threading
    import time
    live, peak, lock = 0, 0, threading.Lock()

    def migrate_user(auth, db, st, src, *a, **k):
        nonlocal live, peak
        with lock:
            live += 1
            peak = max(peak, live)
        time.sleep(0.05)
        with lock:
            live -= 1
            db.conn.execute("DELETE FROM audit_log WHERE source_user=?", (src,))
            db.conn.commit()
    P.end_of_pass(d, None, _settings(), {"gmail"}, _pass(*[f"u{i}@s" for i in range(6)]), migrate_user, wait=lambda *a: None)
    assert peak > 1
