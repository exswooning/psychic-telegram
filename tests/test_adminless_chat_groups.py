"""Adminless Chat and Groups: read as each signed-in person, never as an admin (15 Dec, operator: "build chat and groups")."""
import types

import chat_engine
import groups_engine
import oauth_store


class _Call:
    def __init__(self, data): self.data = data
    def execute(self): return self.data


class _CI:
    """Cloud Identity as one person: groups they are in, and each group's members."""
    def __init__(self, person, direct, members, refuse=False):
        self.person, self.direct, self.members, self.refuse = person, direct, members, refuse
    def groups(self): return self
    def memberships(self): return self
    def searchDirectGroups(self, parent, query, pageToken=None):
        if self.refuse:
            raise RuntimeError("insufficient scopes")
        assert parent == "groups/-" and self.person in query
        return _Call({"memberships": self.direct})
    def list(self, parent, view, pageToken=None):
        return _Call({"memberships": self.members[parent]})


def _mig(people, refusers=()):
    m = object.__new__(groups_engine.GroupMigrator)
    m.settings = types.SimpleNamespace(source_auth="user", user_token_dir="/x")
    m.db = types.SimpleNamespace(audits=[], log_audit=lambda u, i, t, st, msg="": m.db.audits.append((i, st)))
    members = {"groups/1": [{"preferredMemberKey": {"id": "Ann@a.test"}, "roles": [{"name": "MEMBER"}, {"name": "OWNER"}],
                             "type": "USER"},
                            {"preferredMemberKey": {"id": "sub@a.test"}, "type": "GROUP"}]}
    m._ci = lambda person: _CI(person, people[person], members, refuse=person in refusers)
    m.auth = None
    return m


def test_groups_are_found_through_their_signed_in_members_and_read_as_them(monkeypatch):
    sales = {"groupKey": {"id": "Sales@a.test"}, "displayName": "Sales", "group": "groups/1", "description": "Sales team"}
    monkeypatch.setattr(oauth_store, "signed_in", lambda d: ["ann@a.test", "bob@a.test", "cy@a.test"])
    m = _mig({"ann@a.test": [sales], "bob@a.test": [sales], "cy@a.test": []}, refusers={"cy@a.test"})
    assert m.read_groups("source") == [{"email": "sales@a.test", "name": "Sales", "description": "Sales team"}]
    assert m._readers["sales@a.test"] == ("ann@a.test", "groups/1")
    assert m.read_members("source", "sales@a.test") == [
        {"email": "ann@a.test", "role": "OWNER", "type": "USER"},
        {"email": "sub@a.test", "role": "MEMBER", "type": "GROUP"}]
    # Cy unticked the Groups permission: skipped by name, the pass goes on.
    assert ("groups-of:cy@a.test", "SKIPPED") in m.db.audits


def test_a_chat_sender_is_named_through_the_persons_own_directory_view():
    calls = []

    class _People:
        def people(self): return self
        def get(self, resourceName, personFields):
            calls.append(resourceName)
            return _Call({"emailAddresses": [{"value": "Old@x.test"},
                                             {"value": "Ann@a.test", "metadata": {"primary": True}}]})

    e = object.__new__(chat_engine.ChatMigrator)
    e.settings = types.SimpleNamespace(source_auth="user")
    e.source_user, e._email_cache = "bob@a.test", {}
    e.auth = types.SimpleNamespace(source_people=lambda u: _People(),
                                   source_directory=lambda: (_ for _ in ()).throw(AssertionError("admin used")))
    e._retry = lambda fn, label=None: fn()
    assert e._sender_email("users/123") == "ann@a.test"
    assert e._sender_email("users/123") == "ann@a.test" and calls == ["people/123"]


def test_the_targets_chat_app_is_set_up_only_when_google_says_it_is_missing(monkeypatch, tmp_path):
    import json
    import sys

    import admin_secrets
    import ensure_apis
    import main
    key = tmp_path / "k.json"; key.write_text(json.dumps({"project_id": "tgt-1"}))
    s = types.SimpleNamespace(target_sa_key=str(key))
    calls = []
    monkeypatch.setitem(sys.modules, "gcloud_browser_auth", types.SimpleNamespace(
        configure_chat_app=lambda e, p, proj, timeout: calls.append(proj) or (True, "saved")))
    monkeypatch.setattr(admin_secrets, "email_for", lambda side, st=None: "admin@b.test")
    monkeypatch.setattr(admin_secrets, "password_for", lambda side: "x")
    monkeypatch.setattr(ensure_apis, "chat_app_configured", lambda st, t: (True, "ok"))
    assert main._ensure_target_chat_app(s).startswith("no change") and calls == []
    monkeypatch.setattr(ensure_apis, "chat_app_configured", lambda st, t: (None, "probe could not run"))
    assert main._ensure_target_chat_app(s).startswith("no change") and calls == []
    monkeypatch.setattr(ensure_apis, "chat_app_configured", lambda st, t: (False, "Chat app not found"))
    assert main._ensure_target_chat_app(s) == "configured the Chat app in tgt-1" and calls == ["tgt-1"]
