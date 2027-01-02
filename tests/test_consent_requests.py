"""The consent checklist an operator sends and a supervisor approves (api_routes_consent, cpdb.consent_requests)."""
from __future__ import annotations

import inspect
import os
import tempfile

import pytest

import control_plane_db as cpdb
from db import MigrationDB

ITEMS = [{"title": "What moves", "detail": "Email, Drive..."}]


@pytest.fixture
def db(monkeypatch):
    path = tempfile.mktemp(suffix=".db")
    monkeypatch.setenv("MIGRATION_DB", path)
    MigrationDB(path)
    cpdb.apply_migrations()
    yield path
    try:
        os.unlink(path)
    except OSError:
        pass


def test_a_request_waits_then_a_supervisor_decides_it_once(db):
    r = cpdb.request_consent(11, "operator", ITEMS, "client called")
    assert r["status"] == "pending" and r["items"] == ITEMS
    assert cpdb.latest_consent(11)["id"] == r["id"]
    assert [c["id"] for c in cpdb.consents("pending")] == [r["id"]]
    assert cpdb.decide_consent(r["id"], "operator", True) == "self"       # never their own
    assert cpdb.decide_consent(r["id"], "supervisor", True) == "approved"
    assert cpdb.decide_consent(r["id"], "supervisor", False) == "decided"
    got = cpdb.latest_consent(11)
    assert got["status"] == "approved" and got["decided_by"] == "supervisor"
    assert cpdb.consents("pending") == []
    assert cpdb.decide_consent(999, "supervisor", True) == "unknown"


def test_sending_again_replaces_a_pending_request_but_keeps_decided_ones(db):
    a = cpdb.request_consent(11, "op", ITEMS)
    b = cpdb.request_consent(11, "op", ITEMS)
    assert [c["id"] for c in cpdb.consents(None)] == [b["id"]]
    cpdb.decide_consent(b["id"], "sup", False, "storage not checked")
    c = cpdb.request_consent(11, "op", ITEMS)
    assert [x["id"] for x in cpdb.consents(None)] == [c["id"], b["id"]] and a["id"] != b["id"]
    assert cpdb.latest_consent(12) is None


def test_the_routes_guard_who_may_decide_and_what_must_be_ticked():
    import api_server
    decide = inspect.getsource(api_server.consent_decide)
    assert "require_superadmin(op)" in decide and "require_superadmin(op)" in inspect.getsource(api_server.consent_requests)
    assert "_require_account_access" in inspect.getsource(api_server.consent_send)
    assert 'i.get("ticked") is True' in inspect.getsource(api_server.consent_send)
    assert "say why it is disapproved" in decide


def test_a_supervisor_sees_whose_client_it_is_and_which_requests_are_their_own(db):
    """The page said "Migration 9", and refused one's own request only after Approve was pressed (lesson 191)."""
    import asyncio

    import accounts_auth
    import api_server
    aid = accounts_auth.create_account("clinic@example.test", "a-long-password", "Pokhara Clinic")
    cpdb.request_consent(aid, "boss", ITEMS)
    cpdb.request_consent(aid + 1, "operator", ITEMS)            # an account that is gone still reads as something
    boss = api_server.Operator(name="boss", role="admin", account_id=1, is_superadmin=True, login_id=1)
    got = asyncio.run(api_server.consent_requests("pending", boss))["requests"]
    assert [(r["client"], r["mine"]) for r in got] == [(f"Migration {aid + 1}", False), ("Pokhara Clinic", True)]
