"""scripts/ops/make_admin.py: a superadmin login, or a password reset, from one command (a forgotten admin login cost a
one-off script on 6 Dec 2026)."""
import importlib.util
import os
import tempfile

import pytest

import accounts_auth
import control_plane_db as cpdb
from db import MigrationDB

spec = importlib.util.spec_from_file_location("make_admin", os.path.join(os.path.dirname(__file__), "..", "scripts", "ops", "make_admin.py"))
make_admin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(make_admin)


@pytest.fixture
def cp(monkeypatch):
    path = tempfile.mktemp(suffix=".db")
    monkeypatch.setenv("MIGRATION_DB", path)
    MigrationDB(path)
    cpdb.apply_migrations()
    yield
    try:
        os.unlink(path)
    except OSError:
        pass


def test_a_new_superadmin_can_sign_in_with_the_printed_password(cp, capsys):
    assert make_admin.main(["--email", "Boss@Example.test"]) == 0
    out = capsys.readouterr().out
    password = out.split("password:")[1].strip()
    aid = accounts_auth.authenticate("boss@example.test", password)
    assert aid and len(password) == 20
    with cpdb.ro() as c:
        assert c.execute("SELECT is_superadmin FROM accounts WHERE id=?", (aid,)).fetchone()[0] == 1


def test_a_reset_gives_a_new_password_and_ends_a_lockout(cp, capsys):
    _, email, old = make_admin.make("ops@example.test")
    for _ in range(accounts_auth.MAX_LOGIN_ATTEMPTS):
        accounts_auth.authenticate(email, "wrong-password")
    assert accounts_auth.authenticate(email, old) is None                      # locked out
    assert make_admin.main(["--reset", email]) == 0
    new = capsys.readouterr().out.split("password:")[1].strip()
    assert new != old and accounts_auth.authenticate(email, new)
    assert accounts_auth.authenticate(email, old) is None


def test_resetting_a_login_that_does_not_exist_says_so(cp):
    with pytest.raises(SystemExit, match="no login named nobody@example.test"):
        make_admin.reset("nobody@example.test")
