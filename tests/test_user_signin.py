"""SOURCE_AUTH=user: each source user signs in for themselves; no source admin anywhere."""
import base64
import importlib
import json
import os
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fakes import FakePeople
from google.auth.exceptions import RefreshError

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


def id_token(who, **claims):
    """Google's word on whose sign-in it is; `hd` is there for a Workspace account only."""
    said = json.dumps({"email": who, "hd": who.split("@")[1], **claims})
    return f"head.{base64.urlsafe_b64encode(said.encode()).decode().rstrip('=')}.sign"


def _finish(st, tok, who="ann@src.example", **claims):
    """Google's answer to the code, with the ID token that names the account."""
    cfg = {"web": {"client_id": "c", "client_secret": "s"}}
    return user_signin.finish(st, cfg, "http://x/oauth/user-callback", "code", "v",
                              post=lambda url, data: {**tok, "id_token": id_token(who, **claims)})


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
    assert "login_hint=ann%40src.example" in url and "hd=src.example" in url and state in url and verifier not in url


# -- once the old Workspace has another domain (lesson 283) ---------------------------------------------------------------
def test_each_renewal_says_what_the_account_is_called_now(tmp_path, monkeypatch):
    """Without an administrator there, nobody else can."""
    st = _settings(tmp_path, monkeypatch)
    for who in ("ann", "ben", "cat"):
        oauth_store.save_user(st.user_token_dir, f"{who}@src.example", {"refresh_token": who})

    def refresh(self, request):
        if self.refresh_token == "cat":
            raise RefreshError("invalid_grant")
        self._id_token = id_token("Ann@moved.example") if self.refresh_token == "ann" else None
    monkeypatch.setattr("google.oauth2.credentials.Credentials.refresh", refresh)
    assert user_signin.tried(st) == {"ann@src.example": ("", "ann@moved.example"), "ben@src.example": ("", "ben@src.example"),
                                     "cat@src.example": (user_signin.AGAIN, "invalid_grant")}


def test_a_link_from_before_the_switch_goes_on_working(tmp_path, monkeypatch):
    st = _settings(tmp_path, monkeypatch, SOURCE_DOMAIN="old.src.example")
    monkeypatch.setattr("domain_guard.renames", lambda: [{"account_id": 1, "side": "source", "applied_at": "2026-12-17",
                                                          "from_domain": "src.example", "to_domain": "old.src.example"}])
    tok = {"access_token": "a", "refresh_token": "r", "scope": " ".join(USER_SIGNIN_SCOPES)}

    def asked():
        url, *_ = user_signin.start(st, {"web": {"client_id": "c"}}, "http://x/oauth/user-callback", "ann@src.example")
        q = parse_qs(urlsplit(url).query)
        return q["hd"], q.get("login_hint")
    _finish(st, tok, who="ann@old.src.example", sub="1")
    assert asked() == (["old.src.example"], ["ann@old.src.example"])
    # Nobody's works: what it is called now is not known, and Bitport's own name for it may be made up. Ann is still Ann.
    oauth_store.set_aside(st.user_token_dir, "ann@old.src.example", True)
    assert asked() == (["*"], None)
    with pytest.raises(PermissionError, match="not an account of"):
        _finish(st, tok, who="eve@moved.example", sub="2")
    assert _finish(st, tok, who="ann@moved.example", sub="1") == "ann@moved.example"
    assert oauth_store.signed_in(st.user_token_dir) == ["ann@old.src.example"]      # as the ledger knows them


@pytest.mark.parametrize("check", ["verify_sample", "tally", "tenant_verify"])
def test_a_check_that_can_read_nobody_says_so_and_ends(check, tmp_path, monkeypatch, capsys):
    """It would have put "not read" in the place of everything the last one found."""
    st = _settings(tmp_path, monkeypatch)
    monkeypatch.setattr("config.Settings", lambda account_id=None: st)
    oauth_store.save_user(st.user_token_dir, "ann@src.example", {"refresh_token": "r"})
    monkeypatch.setattr(user_signin, "tried", lambda s: oauth_store.set_aside(s.user_token_dir, "ann@src.example", True))
    assert importlib.import_module(check).main([]) == 2
    assert capsys.readouterr().out.startswith("NOT READY: nobody's sign-in to the old Workspace works any more")
    monkeypatch.setattr(user_signin, "tried", lambda s: oauth_store.set_aside(s.user_token_dir, "ann@src.example", False))
    assert user_signin.nobody(st) == ""
    st.source_auth = "admin"
    monkeypatch.setattr(user_signin, "tried", lambda s: pytest.fail("there are no sign-ins to ask about"))
    assert user_signin.nobody(st) == ""


def test_user_mode_never_splits_mail(tmp_path, monkeypatch):
    """No source admin, no DMS: the engine moves all of it."""
    st = _settings(tmp_path, monkeypatch, MAIL_ONLY_WITH_LINKS="true")
    assert st.mail_only_with_links is False


# ------------------------------------------------------------------------------ who else works there (lesson 287)

@pytest.fixture
def office(tmp_path, monkeypatch):
    """Ann's sign-in has ended, Ben and Cy allowed the directory, Dee did not. `asked`: as whom Google was asked."""
    st, asked = _settings(tmp_path, monkeypatch, MIGRATION_DB=str(tmp_path / "m.db")), []
    people = {f"{n}@src.example": FakePeople(f"{n}@src.example", "source") for n in ("ben", "cy", "dee")}
    for n in ("ann", "ben", "cy", "dee"):
        oauth_store.save_user(st.user_token_dir, f"{n}@src.example", {
            "refresh_token": n, "scopes": USER_SIGNIN_SCOPES + ([] if n == "dee" else [user_signin.DIRECTORY])})

    def source_people(who):
        asked.append(who)
        if who not in people:
            raise RefreshError("invalid_grant")
        return people[who]
    monkeypatch.setattr("auth.AuthManager", lambda settings: SimpleNamespace(source_people=source_people))
    return SimpleNamespace(st=st, asked=asked, ben=people["ben@src.example"], cy=people["cy@src.example"])


def test_who_else_works_there_is_read_as_somebody_who_allowed_it(office):
    for n in ("ann", "ben", "cy"):      # the page is open before anybody but Dee signed in
        oauth_store.set_aside(office.st.user_token_dir, f"{n}@src.example", True)
    assert user_signin.colleagues(office.st) == {} and office.asked == []
    for n in ("ann", "ben", "cy"):
        oauth_store.set_aside(office.st.user_token_dir, f"{n}@src.example", False)
    office.ben.directory = {f"p{n}@src.example": f"P {n}" for n in range(1200)} | {"x@second.example": "X"}
    got = user_signin.colleagues(office.st)
    assert len(got) == 1200 and got["p1199@src.example"] == "P 1199"      # every page, by main address, of this domain only
    assert office.asked == ["ann@src.example", "ben@src.example", "ben@src.example"]      # never Dee, and Cy need not be
    office.ben.directory = {"new@src.example": "New"}
    assert user_signin.colleagues(office.st) == got      # a page that is open asks every 15 seconds: not Google
    rows, known = user_signin.everybody(office.st, fresh=True)
    assert known and [(r["user"], r["signedIn"]) for r in rows] == [
        (f"{n}@src.example", n != "new") for n in ("ann", "ben", "cy", "dee", "new")]


def test_an_empty_or_half_read_directory_is_not_known_rather_than_nobody(office):
    """Google answers with an empty list, without an error, where a Workspace keeps its directory from apps."""
    rows, known = user_signin.everybody(office.st)
    assert not known and len(rows) == 4 and office.asked[-1] == "cy@src.example"      # everybody who may look was asked
    office.ben.directory = {f"p{n}@src.example": "Ram Sharma" for n in range(1001)}
    office.ben.fail_after("people.listDirectoryPeople", 1, 403, "forbidden")      # his second page
    office.cy.directory = {"cy@src.example": "Cy"}
    assert user_signin.colleagues(office.st, fresh=True) == {"cy@src.example": "Cy"}
