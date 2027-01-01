"""The least Bitport needs, per route (docs/tasks/minimum-requirements.md), each proven: take it away and Bitport says
exactly what is missing before a run. No tenant is touched: the scopes are refused by a stand-in for Google's token
service, the accounts and sign-ins come from fakes."""
import json
import os
import re
from types import SimpleNamespace

import pytest
from google.auth.exceptions import RefreshError

import config
import oauth_store
import readiness
import start_checks as P
import verify_scopes
from db import MigrationDB, bulk_seed_identities

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOC = open(os.path.join(HERE, "docs", "tasks", "minimum-requirements.md"), encoding="utf-8").read()
G = "https://www.googleapis.com/auth/"


def _real_settings():
    s = config.Settings()
    s.source_domain, s.target_domain = "old.example", "new.example"
    return s


REAL = _real_settings()
SOURCE = verify_scopes.migrate_source_scopes(REAL)
TARGET = verify_scopes.required_scopes(REAL, "target")
OPTIONAL = {side: readiness._optional_scopes(REAL, side) for side in ("source", "target")}
short = lambda scope: scope.rsplit("/", 1)[-1]      # noqa: E731


# -- every scope: missing from the delegation line, it is named before the run ------------------------------------
@pytest.fixture
def tenant(tmp_path, monkeypatch):
    key = tmp_path / "k.json"
    key.write_text(json.dumps({"project_id": "p1", "client_id": "c1"}))
    st = SimpleNamespace(source_domain="old.example", source_admin="admin@old.example", source_sa_key=str(key),
                         target_domain="new.example", target_admin="admin@new.example", target_sa_key=str(key),
                         db_path=str(tmp_path / "none.db"), dry_run=False)
    monkeypatch.setattr(verify_scopes, "migrate_source_scopes", lambda s: SOURCE)
    monkeypatch.setattr(verify_scopes, "required_scopes", lambda s, side: TARGET)
    monkeypatch.setattr(readiness, "_optional_scopes", lambda s, side: OPTIONAL[side])
    monkeypatch.setattr(readiness, "_creds", lambda *a: None)
    monkeypatch.setattr(readiness, "_own_project", lambda p, d, a=None: readiness._row("own project", True))
    import googleapiclient.discovery as disc
    monkeypatch.setattr(disc, "build", lambda *a, **k: SimpleNamespace())
    refused = {"scope": None}
    monkeypatch.setattr(verify_scopes, "probe_scope", lambda key, who, scope: (
        (False, "not delegated") if (scope == refused["scope"] or (isinstance(scope, list) and refused["scope"] in scope))
        else (True, "")))
    return st, refused


@pytest.mark.parametrize("side,scope", [("source", s) for s in SOURCE] + [("target", s) for s in TARGET])
def test_every_scope_a_run_asks_for_is_named_when_the_line_lacks_it(tenant, side, scope):
    st, refused = tenant
    refused["scope"] = scope
    row = next(r for r in readiness.check(st, side, "migrate")["checks"] if r["name"] == "delegation")
    assert short(scope) in row["detail"]
    if scope in OPTIONAL[side]:
        assert row["ok"] is True and "optional scope(s) not granted, those passes switch off" in row["detail"]
    else:
        want = SOURCE if side == "source" else TARGET
        assert row["ok"] is False and f"1 of {len(want)} scopes do not mint as" in row["detail"]


# -- the document lists every scope Bitport can ask for, and its narrowing candidates stay true -------------------
def test_the_document_names_every_scope_bitport_can_ask_for():
    asked = set(SOURCE) | set(TARGET) | set(config.USER_SIGNIN_SCOPES) | set(config.USER_SIGNIN_OPTIONAL_SCOPES)
    missing = sorted(short(s) for s in asked if f"`{short(s)}`" not in DOC)
    assert missing == []


NARROWED = {"target": {"gmail.insert": "gmail.modify", "gmail.labels": "gmail.modify"},
            "source": {"spreadsheets.readonly": "drive.readonly", "documents.readonly": "drive.readonly",
                       "presentations.readonly": "drive.readonly"}}


def test_the_narrowed_scopes_are_no_longer_asked_and_the_scope_that_covers_them_is():
    """Lesson 148, the operator's go (27 Dec 2026): Google's references (the document's sources) list the covering
    scope for each method Bitport calls, so the others added nothing."""
    import native_api
    for side, pairs in NARROWED.items():
        asked = {short(s) for s in (SOURCE if side == "source" else TARGET)}
        for dropped, covering in pairs.items():
            assert dropped not in asked and covering in asked, (side, dropped)
    assert native_api.SOURCE_SCOPES == []


def test_account_creation_and_groups_are_asked_only_while_their_passes_run():
    import dataclasses
    off = dataclasses.replace(REAL, auto_provision_users=False, migrate_groups=False, migrate_sso=False)
    assert G + "admin.directory.user" in TARGET
    assert G + "admin.directory.user" not in verify_scopes.required_scopes(off, "target")
    assert G + "admin.directory.group.readonly" in config.source_scopes(REAL)
    assert G + "admin.directory.group.readonly" not in config.source_scopes(off)
    sso_only = dataclasses.replace(off, migrate_sso=True)       # SSO reads a group to carry a profile assigned to it
    assert G + "admin.directory.group.readonly" in config.source_scopes(sso_only)


# -- the new pre-flight rows ------------------------------------------------------------------------------------
def _ledger(tmp_path, pairs):
    path = str(tmp_path / "ledger.db")
    d = MigrationDB(path)
    bulk_seed_identities(d, pairs)
    d.close()
    return path


def test_a_mapped_person_without_an_account_on_the_new_side_is_named(tmp_path):
    st = SimpleNamespace(db_path=_ledger(tmp_path, [("a@old.example", "a@new.example"), ("b@old.example", "b@new.example")]),
                         auto_provision_users=True, target_domain="new.example")
    assert P.check_target_accounts(st, listed=lambda: {"a@new.example", "b@new.example"}) == P._row(
        "target accounts", True, "all 2 exist")
    assert P.check_target_accounts(st, listed=lambda: {"a@new.example"}) == P._row(
        "target accounts", True, "1 will be created, each taking a licence seat: b@new.example")
    st.auto_provision_users = False
    assert P.check_target_accounts(st, listed=lambda: {"a@new.example"}) == P._row(
        "target accounts", False, "1 mapped people have no account on the target, and Bitport may not create them "
                                  "(AUTO_PROVISION_USERS is off): b@new.example")

    def refused():
        raise RuntimeError("unauthorized_client")
    assert P.check_target_accounts(st, listed=refused)["ok"] is None


def test_adminless_names_who_has_not_signed_in_and_whose_sign_in_no_longer_works(tmp_path, monkeypatch):
    tokens = str(tmp_path / "tokens")
    for who in ("a@old.example", "b@old.example"):
        oauth_store.save_user(tokens, who, {"refresh_token": who})
    st = SimpleNamespace(source_auth="user", user_token_dir=tokens, db_path=_ledger(tmp_path, [
        ("a@old.example", "a@new.example"), ("b@old.example", "b@new.example"), ("c@old.example", "c@new.example")]))

    ended, google = RefreshError("invalid_grant: Token has been expired or revoked."), {}

    def refresh(self, request):
        if self.refresh_token in google:
            raise google[self.refresh_token]
    monkeypatch.setattr("google.oauth2.credentials.Credentials.refresh", refresh)
    google["b@old.example"] = ended
    assert P.check_signins(st) == P._row("sign-ins", True, (
        "1 of 3 signed in and working; no sign-in yet: c@old.example; "
        "no longer works (send their link again): b@old.example"))
    google["a@old.example"] = OSError("no network")
    assert P.check_signins(st)["ok"] is None      # unknown is no refusal
    google["a@old.example"] = ended
    assert P.check_signins(st)["ok"] is False
    assert P.check_signins(SimpleNamespace(source_auth="admin")) is None


def test_the_box_needs_python_3_12_and_memory_for_one_job():
    small = P.check_box(probe=lambda: SimpleNamespace(ram_usable_gb=0.05), version=(3, 11))
    assert small[0] == P._row("python", False, "Python 3.11: Bitport needs 3.12 or later")
    assert small[1]["ok"] is False and small[1]["detail"].endswith("stop another job or add memory")
    assert [r["ok"] for r in P.check_box(probe=lambda: SimpleNamespace(ram_usable_gb=2.0), version=(3, 14))] == [True, True]


def test_the_pre_flight_asks_exactly_this_and_nothing_about_dns_or_the_switch(monkeypatch):
    """DNS, the domain switch and writes to the old side are not needed to start (the document's 'Not needed')."""
    monkeypatch.setenv("BITPORT_PREFLIGHT", "1")
    monkeypatch.setattr(P, "check_network", lambda: P._row("network", True, "up"))
    monkeypatch.setattr(P, "check_disk", lambda path: P._row("disk", True, "40% used"))
    monkeypatch.setattr(P, "check_upgrade", lambda: P._row("upgrade", True, "none"))
    monkeypatch.setattr(P, "check_target_accounts", lambda s: P._row("target accounts", True, "all 3 exist"))
    st = SimpleNamespace(scratch_dir="", source_domain="old.example", target_domain="new.example", source_auth="user",
                         user_token_dir="", db_path="")
    rows = P.check(st, needs_dms=True, ready=lambda s: [P._row("source ready", True, "ok"),
                                                         P._row("target ready", True, "ok")])
    assert [r["name"] for r in rows] == ["network", "disk", "upgrade", "dms login", "user map", "shared target",
                                         "python", "memory", "target accounts", "sign-ins", "source ready",
                                         "target ready"]
    assert not [r for r in rows if re.search(r"dns|mx|switch|rename", r["name"])]
