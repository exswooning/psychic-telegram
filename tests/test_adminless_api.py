"""Adminless through Bitport's own API: the public sign-in link and callback, the per-account switch, and the client check."""
import json
import os

import pytest

pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402
from google.auth.exceptions import RefreshError  # noqa: E402

import api_server  # noqa: E402
import user_signin  # noqa: E402
from config import Settings  # noqa: E402

CLIENT = {"web": {"client_id": "cid", "client_secret": "sec",
                  "redirect_uris": ["http://localhost:8765/oauth/user-callback",
                                    "https://bitport.example/api/v2/signin/callback"]}}


def _user_settings(tmp_path, monkeypatch):
    keys = tmp_path / "keys"
    keys.mkdir(exist_ok=True)
    (keys / "user-oauth-client.json").write_text(json.dumps(CLIENT))
    monkeypatch.setenv("SOURCE_AUTH", "user")
    monkeypatch.setenv("SOURCE_DOMAIN", "src.example")
    monkeypatch.setenv("TARGET_SA_KEY", str(keys / "target-sa.json"))
    monkeypatch.setattr(api_server, "Settings", lambda account_id=None: Settings())


def test_client_check_names_what_is_wrong_and_prefers_the_api_callback(monkeypatch):
    monkeypatch.delenv("BITPORT_SIGNIN_ORIGIN", raising=False)
    monkeypatch.setenv("BITPORT_CLIENT_ORIGIN", "https://bitport.example/")      # its public address
    without = {"web": {"client_id": "a", "client_secret": "b", "redirect_uris": ["https://bitport.example/"]}}
    assert "Make a new client" in user_signin.check_client({"web": {}})
    assert "https://bitport.example/api/v2/signin/callback" in user_signin.check_client(without)
    assert user_signin.check_client(CLIENT) == ""
    assert user_signin._redirect(CLIENT) == "https://bitport.example/api/v2/signin/callback"
    monkeypatch.setenv("BITPORT_CLIENT_ORIGIN", "https://moved.example")          # made for another address
    moved = {"web": {**CLIENT["web"], "redirect_uris": CLIENT["web"]["redirect_uris"][1:]}}
    assert "https://moved.example/api/v2/signin/callback" in user_signin.check_client(moved)


@pytest.fixture
def api(tmp_path, monkeypatch):
    """The API as an operator on account 7, whose new Workspace is connected: (client, what was saved, the keys folder)."""
    keys, saved = tmp_path / "keys", []
    keys.mkdir()
    for k, v in {"SOURCE_DOMAIN": "", "SOURCE_ADMIN": "", "TARGET_DOMAIN": "new.example", "SOURCE_SA_KEY": str(keys / "source-sa.json"),
                 "TARGET_SA_KEY": str(keys / "target-sa.json"), "BITPORT_CLIENT_ORIGIN": "https://bitport.example"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(Settings, "_load_account_tenant_config", lambda self: None)
    monkeypatch.setattr(api_server, "require_login", lambda op: None)
    monkeypatch.setattr(api_server, "_require_account_access", lambda aid, op: None)
    monkeypatch.setattr(api_server.accounts_auth, "update_tenant_config", lambda aid, side, **kw: saved.append((aid, side, kw)))
    monkeypatch.setattr("job_admission.list_active", lambda: [])
    api_server.app.dependency_overrides[api_server.operator] = lambda: api_server.Operator(name="op", role="admin", account_id=7)
    yield TestClient(api_server.app), saved, keys
    api_server.app.dependency_overrides.clear()


def test_the_page_can_say_what_the_sign_in_file_needs_before_there_is_one(api):
    """Nothing said which address to put into the app, so a file made without asking could not work (lesson 234)."""
    client, *_ = api
    assert client.get("/api/v2/signins?account_id=7").json() == {
        "adminless": False, "domain": "", "returnAddress": "https://bitport.example/api/v2/signin/callback"}


def test_the_old_domain_comes_with_the_sign_in_file(api):
    """No administrator's sign-in tells it on this route, and nobody asked: everyone was turned away as a stranger (lesson 234)."""
    client, saved, keys = api
    put = lambda d: client.put(f"/api/v2/signins/client?account_id=7&domain={d}", json=CLIENT)      # noqa: E731
    assert put("").status_code == 400 and put("not a domain").status_code == 400
    assert put("new.example").status_code == 409                                                    # the new Workspace's
    assert not saved and not (keys / "user-oauth-client.json").exists()
    assert put("Info@Old.example").status_code == 200
    assert saved == [(7, "source", {"domain": "old.example"})]
    assert (keys / "user-oauth-client.json").stat().st_mode & 0o777 == 0o600


def test_a_source_its_administrator_connected_keeps_its_domain(api, monkeypatch):
    client, saved, keys = api
    monkeypatch.setenv("SOURCE_DOMAIN", "old.example")
    (keys / "source-sa.json").write_text("{}")
    r = client.put("/api/v2/signins/client?account_id=7&domain=other.example", json=CLIENT)
    assert r.status_code == 409 and "already connected" in r.json()["detail"] and not saved


def test_the_check_asks_google_about_each_sign_in_and_names_the_services_that_are_off(api, monkeypatch, tmp_path):
    import oauth_store
    import readiness
    client, _, keys = api
    monkeypatch.setenv("SOURCE_DOMAIN", "old.example")
    monkeypatch.setenv("MIGRATION_DB", str(tmp_path / "none.db"))
    (keys / "user-oauth-client.json").write_text(json.dumps(CLIENT))
    for who in ("ann@old.example", "ben@old.example"):
        oauth_store.save_user(str(keys / "user-tokens"), who, {"refresh_token": who, "obtained": "2027-01-01"})

    def refresh(self, request):
        if self.refresh_token == "ben@old.example":
            raise RefreshError("invalid_grant")
    monkeypatch.setattr("google.oauth2.credentials.Credentials.refresh", refresh)
    monkeypatch.setattr(readiness, "app_services", lambda s, who: [
        {"name": "service: Drive", "ok": False, "detail": f"Google Drive is switched off, {who}"}, {"name": "service: Gmail", "ok": True, "detail": ""}])
    assert client.get("/api/v2/signins?account_id=7").json()["signedIn"] == 2      # nobody asked Google
    out = client.get("/api/v2/signins?account_id=7&check=true").json()
    assert out["off"] == ["Google Drive is switched off, ['ann@old.example']"] and out["localOnly"] is False
    ann, ben = out["people"]
    assert ann == {"user": "ann@old.example", "signedIn": True, "again": False, "since": "2027-01-01", "status": None,
                   "link": "https://bitport.example/api/v2/signin?account=7&u=ann%40old.example"}
    assert (ben["signedIn"], ben["again"], out["signedIn"]) == (False, True, 1)
    assert client.get("/api/v2/signins?account_id=7").json()["people"][1]["again"] is True      # it stays said


def test_a_finished_migrations_link_is_not_active(api, monkeypatch):
    """Approved: nothing more is read there, and a sign-in opened later would only be kept (lesson 274)."""
    client, _, keys = api
    monkeypatch.setenv("SOURCE_DOMAIN", "old.example")
    (keys / "user-oauth-client.json").write_text(json.dumps(CLIENT))
    opened = lambda: client.get("/api/v2/signin?account=7&u=ann@old.example", follow_redirects=False).status_code  # noqa: E731
    assert opened() == 302
    monkeypatch.setattr("domain_guard.finished", lambda domain="", account_id=None: "approved" if account_id == 7 else "")
    assert opened() == 404


def test_a_sign_in_file_nobody_can_use_is_an_error_and_not_the_end_of_the_server(api):
    """It was SystemExit, which ends whatever it is raised in: the public link could have stopped Bitport."""
    with pytest.raises(ValueError, match="no redirect URI"):
        user_signin._redirect({"web": {"client_id": "a", "client_secret": "b", "redirect_uris": ["https://elsewhere.example/"]}})


def test_an_uploaded_sign_in_app_makes_the_account_adminless(tmp_path, monkeypatch):
    keys = tmp_path / "keys"
    keys.mkdir()
    monkeypatch.delenv("SOURCE_AUTH", raising=False)
    monkeypatch.setenv("TARGET_SA_KEY", str(keys / "target-sa.json"))
    monkeypatch.setattr(Settings, "_load_account_tenant_config", lambda self: None)
    assert Settings(account_id=99).source_auth == "admin"
    (keys / "user-oauth-client.json").write_text(json.dumps(CLIENT))
    s = Settings(account_id=99)
    assert s.source_auth == "user" and s.mail_only_with_links is False


def test_sign_in_link_goes_to_google_and_the_callback_keeps_the_token(tmp_path, monkeypatch):
    _user_settings(tmp_path, monkeypatch)
    seen = {}

    def finish(settings, cfg, redirect, code, verifier):
        seen.update(code=code, verifier=verifier, redirect=redirect)
        return "ann@src.example"
    monkeypatch.setattr(user_signin, "finish", finish)
    c = TestClient(api_server.app)
    r = c.get("/api/v2/signin?account=7&u=ann@src.example", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith("https://accounts.google.com/")
    assert "login_hint=ann%40src.example" in r.headers["location"] and "hd=src.example" in r.headers["location"]
    state = [p.split("=", 1)[1] for p in r.headers["location"].split("&") if p.startswith("state=")][0]
    r = c.get(f"/api/v2/signin/callback?state={state}&code=abc")
    assert r.status_code == 200 and "ann@src.example is connected" in r.text
    assert seen["code"] == "abc" and seen["redirect"].endswith("/api/v2/signin/callback")
    assert c.get(f"/api/v2/signin/callback?state={state}&code=abc").status_code == 400   # a state is used once


def test_a_refused_or_wrong_sign_in_is_said_plainly(tmp_path, monkeypatch):
    _user_settings(tmp_path, monkeypatch)
    monkeypatch.setattr(user_signin, "finish", lambda *a: (_ for _ in ()).throw(PermissionError("x@other is not an account")))
    c = TestClient(api_server.app)
    loc = c.get("/api/v2/signin?account=7", follow_redirects=False).headers["location"]
    state = [p.split("=", 1)[1] for p in loc.split("&") if p.startswith("state=")][0]
    assert "not an account" in c.get(f"/api/v2/signin/callback?state={state}&code=c").text
    # What they can do nothing about is the operator's to read, not theirs.
    monkeypatch.setattr(user_signin, "finish", lambda *a: (_ for _ in ()).throw(RuntimeError("invalid_client: secret deleted")))
    loc = c.get("/api/v2/signin?account=7", follow_redirects=False).headers["location"]
    state = [p.split("=", 1)[1] for p in loc.split("&") if p.startswith("state=")][0]
    page = c.get(f"/api/v2/signin/callback?state={state}&code=c").text
    assert "invalid_client" not in page and "Tell whoever sent you this link" in page
    assert "did not allow" in c.get("/api/v2/signin/callback?error=access_denied").text


def test_an_account_with_an_admin_has_no_active_link(monkeypatch):
    monkeypatch.setenv("SOURCE_AUTH", "admin")
    monkeypatch.setattr(api_server, "Settings", lambda account_id=None: Settings())
    r = TestClient(api_server.app).get("/api/v2/signin?account=5", follow_redirects=False)
    assert r.status_code == 404 and "not active" in r.text


def test_people_lists_who_should_and_who_did_sign_in(tmp_path, monkeypatch):
    import oauth_store
    _user_settings(tmp_path, monkeypatch)
    monkeypatch.setenv("MIGRATION_DB", str(tmp_path / "m.db"))
    s = Settings()
    s.db_path = str(tmp_path / "m.db")
    from db import MigrationDB
    db = MigrationDB(s.db_path)
    db.conn.execute("INSERT INTO identity_map (source_email, target_email, entity_type, status) "
                    "VALUES ('bob@src.example','bob@t.example','user','mapped')")
    db.conn.commit()
    oauth_store.save_user(s.user_token_dir, "ann@src.example", {"account": "ann@src.example", "obtained": "2026-12-14"})
    rows = {r["user"]: r for r in user_signin.people(s)}
    assert rows["ann@src.example"]["signedIn"] and not rows["bob@src.example"]["signedIn"]
    assert (rows["ann@src.example"]["status"], rows["bob@src.example"]["status"]) == (None, "mapped")
    import switch_addresses      # and the User map lists who signed in and is not in the migration (it showed nobody)
    monkeypatch.setattr("config.Settings", lambda account_id=None: s)
    assert switch_addresses.left_out(7, {"bob@src.example": "bob@t.example"}) == ["ann@src.example"]
    assert switch_addresses.left_out(7, {"ann@src.example": "ann@t.example"}) == []
    assert os.path.isdir(s.user_token_dir)


def test_an_adminless_run_moves_all_its_mail_by_the_engine(monkeypatch):
    import config
    monkeypatch.setattr(config, "Settings", lambda account_id=None: type("S", (), {"source_auth": "user"})())
    assert api_server._adminless_mail_mode(12, "split") == "engine"
    assert api_server._adminless_mail_mode(12, None) == "engine"
    monkeypatch.setattr(config, "Settings", lambda account_id=None: type("S", (), {"source_auth": "admin"})())
    assert api_server._adminless_mail_mode(5, "split") == "split"


def test_choosing_keep_cannot_turn_it_on_for_an_adminless_run_but_chat_can(monkeypatch):
    import main
    monkeypatch.setattr("fidelity.dropped", lambda: set())
    s = type("S", (), {"source_auth": "user", "migrate_keep": False, "migrate_chat": False,
                       "migrate_contacts": False, "migrate_tasks": False})()
    asked = {"keep", "chat", "contacts", "tasks"}
    main._enable_selected_services(s, asked)
    assert (s.migrate_keep, s.migrate_chat, s.migrate_contacts, s.migrate_tasks) == (False, True, True, True)
    assert asked == {"chat", "contacts", "tasks"}      # so no run ends with "keep: 0 items" (lesson 289)


def test_a_localhost_sign_in_app_is_refused_from_other_computers(tmp_path, monkeypatch):
    _user_settings(tmp_path, monkeypatch)
    local = {"web": {"client_id": "cid", "client_secret": "sec", "redirect_uris": ["http://localhost:8765/oauth/user-callback"]}}
    (tmp_path / "keys" / "user-oauth-client.json").write_text(json.dumps(local))
    c = TestClient(api_server.app)
    r = c.get("/api/v2/signin?account=7", headers={"host": "bitport.example"}, follow_redirects=False)
    assert r.status_code == 409 and "other computers" in r.text
    r = c.get("/api/v2/signin?account=7", headers={"host": "localhost:8765"}, follow_redirects=False)
    assert r.status_code == 302


def test_who_has_not_signed_in_is_on_the_card_with_their_own_link(api, monkeypatch, tmp_path):
    """Only who signed in stood there, so nobody saw that info@ was missing until it was too late (lesson 287)."""
    import oauth_store
    client, _, keys = api
    monkeypatch.setenv("SOURCE_DOMAIN", "old.example")
    monkeypatch.setenv("MIGRATION_DB", str(tmp_path / "none.db"))
    (keys / "user-oauth-client.json").write_text(json.dumps(CLIENT))
    oauth_store.save_user(str(keys / "user-tokens"), "ben@old.example", {"refresh_token": "r"})
    assert client.get("/api/v2/signins?account_id=7").json()["everybody"] is False      # he did not allow Bitport to look
    monkeypatch.setattr(user_signin, "colleagues", lambda s, fresh: {"info@old.example": "Info", "ben@old.example": "Ben"})
    out = client.get("/api/v2/signins?account_id=7").json()
    assert [(p["user"], p["signedIn"]) for p in out["people"]] == [("ben@old.example", True), ("info@old.example", False)]
    assert out["everybody"] is True and out["signedIn"] == 1 and out["people"][1]["link"].endswith("u=info%40old.example")
