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


def test_a_kept_login_follows_its_workspace_through_a_domain_switch(monkeypatch, tmp_path):
    """infinex, before its switch (29 Dec 2026): afterwards the old Workspace's kept address is the new one's admin, and the
    clean-up would have signed in there. gorkhatweed: nobody recorded what its old Workspace is called now."""
    import admin_secrets
    import domain_guard
    monkeypatch.setattr(admin_secrets, "LOGIN_DIR", str(tmp_path / "logins"))
    monkeypatch.setattr(admin_secrets, "ACCOUNT_LOGIN_DIR", str(tmp_path / "accounts"))
    row = lambda side, frm, to, by="domain watch", at="2026-12-30": {      # noqa: E731
        "account_id": 13, "side": side, "from_domain": frm, "to_domain": to, "recorded_by": by, "applied_at": at}
    seen = []
    monkeypatch.setattr(domain_guard, "renames", lambda: seen)
    admin_secrets.save_teardown_login(13, "source", "Info@x.example", "old-pw")
    admin_secrets.save_teardown_login(13, "target", "info@new.x.example", "new-pw")
    kept = lambda: [admin_secrets.teardown_login(13, s)[0] for s in ("source", "target")]      # noqa: E731
    seen[:] = [row("source", "x.example", "old.x.example", by="boss", at=None)]
    assert kept() == ["Info@x.example", "info@new.x.example"]             # only planned: nothing has changed in Google
    seen[:] = [row("source", "x.example", "old.x.example")]
    assert kept() == ["Info@old.x.example", "info@new.x.example"]         # half way
    seen.append(row("target", "new.x.example", "x.example"))
    assert kept() == ["Info@old.x.example", "info@x.example"]
    seen[:] = [row("target", "new.x.example", "x.example", at=None)]      # the old one's new name was never seen
    assert kept() == ["", "info@x.example"] and admin_secrets.teardown_login(13, "source") == ("", "")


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
