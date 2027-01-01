"""SOURCE_AUTH=user: each source user signs in for themselves; no source admin anywhere."""
import base64
import json
import os

import pytest

import oauth_store
import user_signin
from config import USER_AUTH_OFF, USER_SIGNIN_SCOPES, Settings


def _settings(tmp_path, monkeypatch, **env):
    monkeypatch.setenv("SOURCE_AUTH", "user")
    monkeypatch.setenv("SOURCE_DOMAIN", "src.example")
    monkeypatch.setenv("TARGET_SA_KEY", str(tmp_path / "keys" / "target-sa.json"))
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return Settings()


def test_user_mode_turns_off_admin_only_passes_and_keeps_tokens_beside_the_keys(tmp_path, monkeypatch):
    st = _settings(tmp_path, monkeypatch)
    assert all(getattr(st, f) is False for f in USER_AUTH_OFF)
    assert st.user_token_dir == str(tmp_path / "keys" / "user-tokens")
    assert st.user_oauth_client == str(tmp_path / "keys" / "user-oauth-client.json")


def test_token_store_per_user_is_private_and_lists_who_signed_in(tmp_path):
    d = str(tmp_path / "tok")
    oauth_store.save_user(d, "Ann@src.example", {"account": "ann@src.example"})
    assert oauth_store.signed_in(d) == ["ann@src.example"]
    assert oauth_store.load_user(d, "ann@src.example")["account"] == "ann@src.example"
    assert oct(os.stat(os.path.join(d, "ann@src.example.json")).st_mode & 0o777) == "0o600"
    assert oauth_store.load_user(d, "bob@src.example") is None
    with pytest.raises(ValueError):
        oauth_store.save_user(d, "../x", {})


def test_a_sign_in_is_kept_whole_or_not_at_all(tmp_path, monkeypatch):
    """A run can read it at the moment it is written: half a file was nobody's sign-in (lesson 274)."""
    d = str(tmp_path / "tok")
    oauth_store.save_user(d, "ann@src.example", {"refresh_token": "first"})

    def half(data, fh, **kw):
        fh.write('{"refresh')
        assert oauth_store.load_user(d, "ann@src.example") == {"refresh_token": "first"}
        raise OSError("no space left on device")
    with monkeypatch.context() as m:
        m.setattr(oauth_store.json, "dump", half)
        with pytest.raises(OSError):
            oauth_store.save_user(d, "ann@src.example", {"refresh_token": "second"})
    assert oauth_store.load_user(d, "ann@src.example") == {"refresh_token": "first"}


def test_one_google_refuses_is_set_aside_and_goes_with_the_others_at_the_end(tmp_path):
    d, revoked = str(tmp_path / "tok"), []
    for who in ("ann@src.example", "ben@src.example"):
        oauth_store.save_user(d, who, {"refresh_token": who[:3]})
    oauth_store.set_aside(d, "ben@src.example", True)
    assert oauth_store.signed_in(d) == ["ann@src.example"] and oauth_store.load_user(d, "ben@src.example") is None
    assert oauth_store.signed_in(d, oauth_store.REFUSED) == ["ben@src.example"]
    oauth_store.set_aside(d, "ben@src.example", False)                 # the app was blocked by mistake
    assert oauth_store.load_user(d, "ben@src.example") == {"refresh_token": "ben"}
    oauth_store.set_aside(d, "ben@src.example", True)
    oauth_store.save_user(d, "ben@src.example", {"refresh_token": "new"})
    assert oauth_store.signed_in(d, oauth_store.REFUSED) == []         # signed in again: the old one is gone
    oauth_store.set_aside(d, "ben@src.example", True)
    assert oauth_store.forget_users(d, revoked.append) == ["ann@src.example", "ben@src.example"]
    assert revoked == ["ann", "new"] and os.listdir(d) == []


def test_a_user_who_has_not_signed_in_gets_no_source_credential(tmp_path, monkeypatch):
    from auth import AuthManager
    st = _settings(tmp_path, monkeypatch)
    a = AuthManager(st)
    with pytest.raises(PermissionError, match="has not signed in"):
        a._credentials("source", "admin@src.example")
    oauth_store.save_user(st.user_token_dir, "ann@src.example", {"account": "bob@src.example", "refresh_token": "r"})
    with pytest.raises(PermissionError, match="belongs to"):
        a._credentials("source", "ann@src.example")


def test_source_users_are_the_ones_who_signed_in(tmp_path, monkeypatch):
    from auth import AuthManager, list_domain_users
    st = _settings(tmp_path, monkeypatch)
    for u in ("ann@src.example", "x@other.example"):
        oauth_store.save_user(st.user_token_dir, u, {"account": u})
    assert list_domain_users(AuthManager(st), "source", "src.example") == ["ann@src.example"]


def test_scope_audit_skips_the_source_in_user_mode(tmp_path, monkeypatch):
    import scope_guard
    st = _settings(tmp_path, monkeypatch)
    assert all(g.tenant != "source" for g in scope_guard.audit(st, ("source",)))


def _finish(st, tok, who="ann@src.example", **claims):
    """Google's answer to the code, with the ID token that names the account; `hd` is there for a Workspace account only."""
    said = base64.urlsafe_b64encode(json.dumps({"email": who, "hd": who.split("@")[1], **claims}).encode()).decode().rstrip("=")
    cfg = {"web": {"client_id": "c", "client_secret": "s"}}
    return user_signin.finish(st, cfg, "http://x/oauth/user-callback", "code", "v",
                              post=lambda url, data: {**tok, "id_token": f"head.{said}.sign"})


def test_finish_keeps_the_token_of_a_user_of_the_source(tmp_path, monkeypatch):
    st = _settings(tmp_path, monkeypatch)
    tok = {"access_token": "a", "refresh_token": "r", "scope": " ".join(USER_SIGNIN_SCOPES)}
    assert _finish(st, tok, who="Ann@src.example") == "ann@src.example"
    assert oauth_store.load_user(st.user_token_dir, "ann@src.example")["refresh_token"] == "r"


def test_finish_refuses_unticked_permissions_another_domain_and_no_refresh_token(tmp_path, monkeypatch):
    st = _settings(tmp_path, monkeypatch)
    full = " ".join(USER_SIGNIN_SCOPES)
    with pytest.raises(PermissionError, match="unticked"):
        _finish(st, {"access_token": "a", "refresh_token": "r", "scope": full.replace(USER_SIGNIN_SCOPES[2], "")})
    with pytest.raises(PermissionError, match="not an account of"):
        _finish(st, {"access_token": "a", "refresh_token": "r", "scope": full}, who="eve@else.example")
    with pytest.raises(PermissionError, match="no lasting"):
        _finish(st, {"access_token": "a", "scope": full})
    # A Google account of their own that carries the work address: aussieintl.com's europeapplication@ would be one.
    with pytest.raises(PermissionError, match="personal Google account"):
        _finish(st, {"access_token": "a", "refresh_token": "r", "scope": full}, hd=None)
    assert oauth_store.signed_in(st.user_token_dir) == []


def test_start_asks_for_offline_consent_with_pkce(tmp_path, monkeypatch):
    st = _settings(tmp_path, monkeypatch)
    url, state, verifier = user_signin.start(st, {"web": {"client_id": "c"}}, "http://x/oauth/user-callback", "ann@src.example")
    assert "access_type=offline" in url and "prompt=consent" in url and "code_challenge_method=S256" in url
    assert "login_hint=ann%40src.example" in url and state in url and verifier not in url


def test_user_mode_never_splits_mail(tmp_path, monkeypatch):
    """No source admin, no DMS: the engine moves all of it."""
    st = _settings(tmp_path, monkeypatch, MAIL_ONLY_WITH_LINKS="true")
    assert st.mail_only_with_links is False
