"""Incidents that nothing could close (62 open on a. -> b., 6 Dec 2026): a held user once the DMS delivered them, a DMS exit 2 once
the mailboxes its count check blocked count fine, a pass failure once none is left in the ledger, and an older incident of
one recurring condition once a newer one stands for it. Only evidence closes one."""
import json

import pytest

import control_plane_db as cpdb
import notify
import run_watch as W
from db import MigrationDB

OK = {"checked_at": "2026-12-05T10:00:00Z"}


@pytest.fixture
def cp(tmp_path, monkeypatch):
    path = str(tmp_path / "cp.db")
    cpdb.apply_migrations(path)
    monkeypatch.setattr(cpdb, "_db_path", lambda: path)
    monkeypatch.setattr(W, "INCIDENT_DIR", str(tmp_path / "incidents"))
    monkeypatch.setattr(notify, "send", lambda *a, **k: [])


@pytest.fixture
def ledger(tmp_path):
    path = str(tmp_path / "ledger.db")
    d = MigrationDB(path)
    d.conn.execute("CREATE TABLE IF NOT EXISTS mail_count_checks (checked_at TEXT NOT NULL, report TEXT NOT NULL)")
    d.conn.commit()
    d.close()
    return path


def _check(path, at, users):
    d = MigrationDB(path)
    d.conn.execute("INSERT INTO mail_count_checks VALUES (?,?)", (at, json.dumps({"users": users, "blocked": sum(
        1 for u in users if u["verdict"] not in ("COUNTS_MATCH", "SOURCE_DUPLICATES"))})))
    d.conn.commit()
    d.close()


def _open(kind, title="t", job="dms", fp=None, aid=2, summary="s"):
    return W.open_incident(kind=kind, title=title, summary=summary, account_id=aid, job_name=job,
                           fingerprint=fp or f"{kind}:{aid}:{title}")[0]


def _sweep(path):
    return dict(W.sweep_cleared(lambda aid: path))


def test_a_held_user_closes_only_when_the_dms_delivered_their_mailbox_after_the_hold(cp, ledger):
    i = _open("dms_user_held", "c01@a.test held back from the DMS")
    assert _sweep(ledger) == {}                                                          # no count check at all
    _check(ledger, "2000-01-01T00:00:00Z", [{"source": "c01@a.test", "verdict": "COUNTS_MATCH"}])
    assert _sweep(ledger) == {}                                                          # delivered before the hold: no proof
    _check(ledger, "2099-01-01T00:00:00Z", [{"source": "c01@a.test", "verdict": "TARGET_SHORT"}])
    assert _sweep(ledger) == {}                                                          # still short
    _check(ledger, "2099-01-02T00:00:00Z", [{"source": "c01@a.test", "verdict": "SOURCE_DUPLICATES"}])
    assert "delivered c01@a.test's mailbox" in _sweep(ledger)[i]


def test_one_held_incident_per_decision_closes_only_when_every_listed_mailbox_is_delivered(cp, ledger):
    """254 separate dms_user_held incidents on a. -> b. (7 Dec 2026); now one per decision, listing them."""
    import dms_pipeline
    i = _open("dms_user_held", "2 user(s) held back from the DMS", fp="dms_user_held:2",
              summary=f"{dms_pipeline.HELD_PREFIX}c01@a.test, c02@a.test\n- c01@a.test: why")
    _check(ledger, "2099-01-01T00:00:00Z", [{"source": "c01@a.test", "verdict": "COUNTS_MATCH"}])
    assert _sweep(ledger) == {}                                                          # c02 not yet
    _check(ledger, "2099-01-02T00:00:00Z", [{"source": "c02@a.test", "verdict": "TARGET_HAS_EXTRAS_WELCOME"}])
    assert "all 2 held mailboxes" in _sweep(ledger)[i]


def test_a_dms_exit_2_closes_when_every_mailbox_its_check_blocked_now_counts_fine(cp, ledger):
    i = _open("crashed", "dms exited with code 2", fp="crashed:2:dms:2")
    _check(ledger, "2000-01-01T00:00:00Z", [{"source": "p1@a.test", "verdict": "TARGET_SHORT"},
                                            {"source": "p2@a.test", "verdict": "COUNTS_MATCH"}])
    assert _sweep(ledger) == {}                                                          # p1 is still short
    _check(ledger, "2099-01-01T00:00:00Z", [{"source": "p2@a.test", "verdict": "COUNTS_MATCH"}])
    assert _sweep(ledger) == {}                                                          # a later check that never looked at p1 proves nothing
    _check(ledger, "2099-01-02T00:00:00Z", [{"source": "p1@a.test", "verdict": "SOURCE_DUPLICATES"}])
    assert "1 mailbox(es) its count check blocked now count fine" in _sweep(ledger)[i]


def test_a_dms_exit_2_with_no_blocked_mailbox_is_never_called_fixed(cp, ledger):
    _open("crashed", "dms exited with code 2", fp="crashed:2:dms:2")
    _check(ledger, "2000-01-01T00:00:00Z", [{"source": "p2@a.test", "verdict": "COUNTS_MATCH"}])
    _check(ledger, "2099-01-01T00:00:00Z", [{"source": "p2@a.test", "verdict": "COUNTS_MATCH"}])
    assert _sweep(ledger) == {}                                                          # it exited 2 for a reason this does not show


def test_an_unexplained_pass_failure_closes_when_none_of_it_is_left_in_the_ledger(cp, ledger):
    shape = W.normalise("server-side copy failed: stopped while waiting out a Google rate limit")
    i = _open("pass_unexplained", "1 user(s) hold failures", job="migrate", fp=f"pass_unexplained:drive:{shape}")
    d = MigrationDB(ledger)
    d.log_audit("u@a.test", "f1", "file", "FAILED", "server-side copy failed: stopped while waiting out a Google rate limit")
    d.close()
    assert _sweep(ledger) == {}
    d = MigrationDB(ledger)
    d.log_audit("u@a.test", "f1", "file", "SUCCESS", "")                                 # the file was copied on a later pass
    d.close()
    assert "none of these failures is left" in _sweep(ledger)[i]


def test_a_stalled_retry_closes_when_what_it_went_on_trying_is_gone(cp, ledger):
    """Once Google answered again the next catch-up brought every one of them, and the notice stayed open for good
    (lesson 305)."""
    def say(item, kind, status, text=""):
        d = MigrationDB(ledger)
        d.log_audit("u@a.test", item, kind, status, text)
        d.close()
    unavailable = "exhausted 4 retries on HTTP 503 (backendError): Service Unavailable"
    say("f1", "file", "FAILED", unavailable)
    say("f2", "file", "FAILED", "no known kind")
    say("e1", "event", "FAILED", unavailable)
    i = _open("pass_retry_stalled", "1 failed item(s) did not move", job="migrate", fp="pass_retry_stalled:drive")
    assert _sweep(ledger) == {}
    say("f1", "file", "SUCCESS")
    assert "none of these failures is left" in _sweep(ledger)[i]      # the rest has a notice of its own, or is another pass's


def test_an_older_incident_of_the_same_recurring_condition_is_superseded_by_the_newest(cp, ledger):
    a = _open("parity_gate", "Not at parity: NOT_PARITY", job="verify", fp="parity_gate:2")
    with cpdb.rw() as c:                                                                  # seen again after the 6 h dedupe window
        c.execute("UPDATE incidents SET last_seen_at='2000-01-01T00:00:00Z' WHERE id=?", (a,))
    b = _open("parity_gate", "Not at parity: UNVERIFIED", job="verify", fp="parity_gate:2")
    assert a != b
    got = _sweep(ledger)
    assert got == {a: f"superseded: #{b} tracks the same condition"}
    assert W.get_incident(b)["status"] != "resolved"                                      # the newest stays open


def test_an_incident_older_than_the_newest_five_hundred_is_still_swept(cp, ledger):
    """Lesson 118: the sweep read the newest 500 open (and 500 acknowledged) incidents only, so an older one whose
    condition had cleared was never closed -- the bug lesson 107 fixed in the verified-case sweep."""
    a = _open("parity_gate", "Not at parity: NOT_PARITY", job="verify", fp="parity_gate:2")
    with cpdb.rw() as c:
        c.execute("UPDATE incidents SET last_seen_at='2000-01-01T00:00:00Z' WHERE id=?", (a,))
    b = _open("parity_gate", "Not at parity: UNVERIFIED", job="verify", fp="parity_gate:2")
    for i in range(500):                                                                  # newer, unrelated, still open
        _open("dms_user_held", f"u{i}@a.test held back from the DMS", fp=f"dms_user_held:2:u{i}@a.test")
    assert len(W.list_incidents("open", limit=None)) == 502
    assert _sweep(ledger) == {a: f"superseded: #{b} tracks the same condition"}


def test_the_not_ready_gate_sees_an_incident_older_than_the_newest_five_hundred(cp):
    """Wipe, reset, seed and a DMS rerun ask this gate first; it read the newest 500 of the account's open
    incidents, so an older 'tenant not ready' one beyond them read as ready (lesson 118)."""
    import oversight
    n = _open("watch_tenant_ready", "the target is not ready", fp="oversight:watch_tenant_ready:2:target")
    with cpdb.rw() as c:
        c.execute("UPDATE incidents SET last_seen_at='2000-01-01T00:00:00Z' WHERE id=?", (n,))
    for i in range(500):
        _open("dms_user_held", f"u{i}@a.test held back from the DMS", fp=f"dms_user_held:2:u{i}@a.test")
    why = oversight.tenant_not_ready(2, "target")
    assert why and f"#{n}" in why


def test_different_conditions_are_never_superseded_by_each_other(cp, ledger):
    a = _open("dms_user_held", "x@a.test held back from the DMS", fp="dms_user_held:2:x@a.test")
    b = _open("dms_user_held", "y@a.test held back from the DMS", fp="dms_user_held:2:y@a.test")
    assert _sweep(ledger) == {} and a != b


def test_an_unreadable_source_closes_when_it_is_read_again_or_the_migration_is_approved(cp, ledger):
    import source_guard
    d = MigrationDB(ledger)
    source_guard.ensure_tables(d)

    def look(at, unreadable):
        d.conn.execute("INSERT INTO source_guard_checks(checked_at, since, verdict, report) VALUES (?,?,?,?)",
                       (at, at, "INCOMPLETE", json.dumps({"sourceUnreadable": unreadable})))
        d.conn.commit()
    iid = _open("source_unreadable", job="source-guard", fp="source-unreadable:2")
    look("2099-01-01T00:00:00Z", True)
    assert iid not in _sweep(ledger)                     # still refusing: stays open
    look("2099-01-02T00:00:00Z", False)
    assert iid in _sweep(ledger)                         # read again: closed
    iid = _open("source_unreadable", job="source-guard", fp="source-unreadable:2:b")
    look("2099-01-03T00:00:00Z", True)
    with cpdb.rw() as c:
        c.execute("INSERT INTO migration_lifecycle(account_id, first_seen_at, approved_at) VALUES (2, '2099-01-01T00:00:00Z', '2099-01-03T00:00:00Z')")
    assert iid in _sweep(ledger)                         # approved: nothing is owed from it
