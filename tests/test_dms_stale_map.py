"""A console that still holds an earlier import's map is not a failure when every mailbox is already delivered
(a. -> b., 7 Dec 2026: the hourly retry opened a crash incident each time); it still is when mail is owed."""
import dms_migrate as D

STALE = {"ok": False, "step": "stale-map", "detail": "x", "did": [], "manual": ""}


def _run(monkeypatch, blocked):
    monkeypatch.setattr(D, "ledger_identities", lambda: "")
    monkeypatch.setattr(D, "start", lambda *a, **k: dict(STALE))
    monkeypatch.setattr(D, "delivery_blocked", lambda users: blocked)
    monkeypatch.setattr("subprocess.call", lambda *a, **k: 0)
    return D._main(["--apply", "--until-done", "5", "--no-tally"])


def test_everything_delivered_is_done_not_failed(monkeypatch):
    assert _run(monkeypatch, 0) == 0


def test_mail_still_owed_stays_a_failure_a_person_decides(monkeypatch):
    assert _run(monkeypatch, 3) == 3


def _fakes(monkeypatch, owed_users, blocked_counts=0):
    import config, db, auth, mail_completion
    seen = {"recorded": None, "counted": False}
    monkeypatch.setattr(config, "Settings", lambda *a, **k: type("S", (), {"db_path": ":memory:"})())
    monkeypatch.setattr(db, "MigrationDB", lambda p: type("D", (), {"close": lambda self: None})())
    monkeypatch.setattr(auth, "AuthManager", lambda st: None)
    monkeypatch.setattr(D, "owes_mail", lambda d, users: users[0] in owed_users)
    monkeypatch.setattr(D, "record_deliveries", lambda st, d, users: seen.update(recorded=list(users)) or 0)
    monkeypatch.setattr(mail_completion, "full_mail_check", lambda st: True)
    monkeypatch.setattr(mail_completion, "compare_mail_counts",
                        lambda *a, **k: seen.update(counted=True, users=list(k["source_users"]), by_id=k["by_id"]) or {"blocked": blocked_counts})
    return seen


def test_only_users_the_ledger_still_owes_are_read_email_by_email(monkeypatch):
    seen = _fakes(monkeypatch, {"b@x"}, blocked_counts=1)
    # The others are still judged, by totals: one short of mail the ledger never saw was called delivered (lesson 168).
    assert D.delivery_blocked(["a@x", "b@x", "c@x"]) == 1
    assert seen["recorded"] == ["b@x"] and (seen["users"], seen["by_id"]) == (["a@x", "c@x"], False)


def test_nobody_owed_is_judged_by_counts_even_when_the_full_check_is_on(monkeypatch):
    seen = _fakes(monkeypatch, set(), blocked_counts=2)
    assert D.delivery_blocked(["a@x", "b@x"]) == 2
    assert seen["recorded"] is None and seen["counted"]
