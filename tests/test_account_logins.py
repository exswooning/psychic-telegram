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
