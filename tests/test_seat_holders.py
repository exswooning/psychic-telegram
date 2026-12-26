"""When the target is out of seats, the failure names the accounts that hold one without being part of the migration (a. -> b.,
6 Dec 2026: an empty fixture held the 300th seat while p120 had none; found by hand)."""
from types import SimpleNamespace

import main
import tenant_capacity as T


class _Dir:
    def __init__(self, users): self.users_, self.calls = users, 0
    def users(self): return self
    def list(self, **kw): self.calls += 1; return self
    def execute(self): return {"users": self.users_}


SETTINGS = SimpleNamespace(target_domain="b.test", target_admin="admin@b.test", db_path="/nonexistent")
USERS = [{"primaryEmail": "Admin@b.test", "isAdmin": True}, {"primaryEmail": "p001@b.test"}, {"primaryEmail": "partner@b.test"},
         {"primaryEmail": "other@b.test"}]


def test_it_names_the_accounts_that_hold_a_seat_outside_the_migration():
    T._SEAT_CACHE.clear()
    got = T.seat_holders_outside_migration(SETTINGS, directory=_Dir(USERS), mapped={"p001@b.test"})
    assert got == ["other@b.test", "partner@b.test"]          # not the admin, not a mapped account


def test_one_listing_serves_every_unseated_user_in_a_run(monkeypatch):
    T._SEAT_CACHE.clear()
    d = _Dir(USERS)
    monkeypatch.setattr("auth.AuthManager", lambda s: SimpleNamespace(directory=lambda side: d))
    s = SimpleNamespace(**{**SETTINGS.__dict__})
    import sqlite3, tempfile, os
    path = tempfile.mktemp(suffix=".db")
    c = sqlite3.connect(path); c.execute("CREATE TABLE identity_map (target_email TEXT)"); c.execute("INSERT INTO identity_map VALUES ('p001@b.test')")
    c.commit(); c.close()
    s.db_path = path
    try:
        a, b = T.seat_holders_outside_migration(s), T.seat_holders_outside_migration(s)
    finally:
        os.unlink(path)
    assert a == b == ["other@b.test", "partner@b.test"] and d.calls == 1


def test_an_error_reading_the_directory_gives_no_advice_not_a_crash():
    T._SEAT_CACHE.clear()

    class Boom:
        def users(self): raise RuntimeError("403")
    assert T.seat_holders_outside_migration(SETTINGS, directory=Boom(), mapped=set()) == []


def test_the_missing_account_message_gains_the_seat_hint(monkeypatch):
    monkeypatch.setattr("tenant_capacity.seat_holders_outside_migration", lambda s: ["partner@b.test"])
    exc = RuntimeError("('invalid_grant: Invalid email or User ID', {})")
    msg = main.explain_user_failure(exc, "p120@a.test", "p120@b.test", SETTINGS)
    assert "out of licensed seats" in msg and "partner@b.test" in msg and "Renaming one" in msg
    monkeypatch.setattr("tenant_capacity.seat_holders_outside_migration", lambda s: [])
    assert "hold a seat" not in main.explain_user_failure(exc, "p120@a.test", "p120@b.test", SETTINGS)
    assert "hold a seat" not in main.explain_user_failure(exc, "p120@a.test", "p120@b.test", None)       # no settings: no advice
