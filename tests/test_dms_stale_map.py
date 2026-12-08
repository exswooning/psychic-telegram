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
