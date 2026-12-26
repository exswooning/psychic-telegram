"""Lesson 8: dwd.env holds one pair's console logins, so any other account's import had to be started by hand. An
account's own /etc/bitport/accounts/<id>.env is read first; dwd.env stays the fallback."""
import webui


def test_an_accounts_own_login_file_is_read_before_the_shared_one(monkeypatch, tmp_path):
    shared = tmp_path / "dwd.env"
    shared.write_text("DWD_PASSWORD_TARGET=shared\n")
    own = tmp_path / "accounts"
    own.mkdir()
    (own / "11.env").write_text("# designz\nDWD_EMAIL=info@b.com\nDWD_PASSWORD_TARGET=own\n")
    monkeypatch.setattr(webui, "DWD_ENV_FILE", str(shared))
    monkeypatch.setenv("BITPORT_ACCOUNT_LOGINS", str(own))
    monkeypatch.setattr(webui, "_account_env", lambda aid: {"TARGET_ADMIN": "info@b.com", "TARGET_DOMAIN": "b.com"})
    assert webui._dms_env(11)["DWD_PASSWORD"] == "own"
    assert webui._dms_env(5)["DWD_PASSWORD"] == "shared"          # no file of its own: the shared one


def test_keeping_the_setup_logins_writes_the_accounts_own_file(monkeypatch, tmp_path):
    """Lesson 118: infinexcreation.com's file was written by hand from the logins its setup kept (26 Dec 2026)."""
    import os
    import admin_secrets
    import start_checks
    monkeypatch.setattr(admin_secrets, "LOGIN_DIR", str(tmp_path / "logins"))
    monkeypatch.setattr(admin_secrets, "ACCOUNT_LOGIN_DIR", str(tmp_path / "accounts"))
    admin_secrets.save_teardown_login(13, "source", "info@old.example", "s-pw")
    path = tmp_path / "accounts" / "13.env"
    assert not path.exists()                                   # no target login yet: the import cannot sign in
    admin_secrets.save_teardown_login(13, "target", "info@new.example", "t=pw!")
    text = path.read_text()
    assert "DWD_EMAIL=info@new.example\nDWD_PASSWORD_TARGET=t=pw!\n" in text
    assert "DWD_EMAIL_SOURCE=info@old.example\nDWD_PASSWORD_SOURCE=s-pw\n" in text
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    row = start_checks.check_dms_login("old.example", "new.example", path=str(path))
    assert row["ok"] is True and "both admins" in row["detail"]
    admin_secrets.save_teardown_login(13, "target", "info@new.example", "ends in a space ")
    assert not path.exists()                                   # a value the lines cannot hold: no file, not a stale one
    admin_secrets.save_teardown_login(13, "target", "info@new.example", "t=pw!")
    admin_secrets.forget_teardown_logins(13)
    assert not path.exists()                                   # teardown takes it with the logins
