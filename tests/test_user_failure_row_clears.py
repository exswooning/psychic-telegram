"""a. -> b., 6 Dec 2026: 193 `user` rows from the 2 Dec network drop, and p071's one refused token, stayed FAILED after
those users finished -- they counted in every report and held watch_unclassified (#435) open. A `user` row is written
only by a failure, so a user who later finishes replaces it."""
import main
from tests.conftest import SRC_USER, TGT_USER


class _Eng:
    def __init__(self, *a, **k):
        self.consolidate_under = None

    def run(self, delta=False):
        return {"files": 0, "folders": 0, "failed": 0}


def _run(auth, db, settings):
    return main.migrate_user(auth, db, settings, SRC_USER, TGT_USER, {"drive"}, False, 0)


def test_a_user_who_later_finishes_replaces_their_failed_row(auth, db, settings, identity, monkeypatch):
    monkeypatch.setattr(main, "DriveMigrator", _Eng)
    db.log_audit(SRC_USER, SRC_USER, "user", "FAILED", "[Errno 110] Connection timed out")
    assert _run(auth, db, settings)["status"] == "DONE"
    assert db.get_audit(SRC_USER, SRC_USER, "user")["status"] == "SUCCESS"
    retries = db.conn.execute("SELECT prev_error, new_status FROM item_retries WHERE item_type='user'").fetchall()
    assert retries and "Errno 110" in retries[0][0] and retries[0][1] == "SUCCESS"      # the fix is on record


def test_a_user_who_never_failed_gets_no_row(auth, db, settings, identity, monkeypatch):
    monkeypatch.setattr(main, "DriveMigrator", _Eng)
    assert _run(auth, db, settings)["status"] == "DONE"
    assert db.get_audit(SRC_USER, SRC_USER, "user") is None


def test_a_user_who_fails_again_keeps_the_failure(auth, db, settings, identity, monkeypatch):
    class Boom(_Eng):
        def run(self, delta=False):
            raise RuntimeError("HTTP 500 boom")
    monkeypatch.setattr(main, "DriveMigrator", Boom)
    db.log_audit(SRC_USER, SRC_USER, "user", "FAILED", "earlier")
    _run(auth, db, settings)
    assert db.get_audit(SRC_USER, SRC_USER, "user")["status"] != "SUCCESS"
