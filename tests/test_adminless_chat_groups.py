"""Adminless Chat and Groups: read as each signed-in person, never as an admin (15 Dec, operator: "build chat and groups")."""
import types

import chat_engine
import groups_engine
import oauth_store
from tests.fakes import http_error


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
            raise http_error(*self.refuse)
        assert parent == "groups/-" and self.person in query
        return _Call({"memberships": self.direct})
    def list(self, parent, view, pageToken=None):
        return _Call({"memberships": self.members[parent]})


def _mig(db, settings, people, refusers):
    settings.source_auth, settings.user_token_dir = "user", "/x"
    m = groups_engine.GroupMigrator(None, db, settings)
    members = {"groups/1": [{"preferredMemberKey": {"id": "Ann@a.test"}, "roles": [{"name": "MEMBER"}, {"name": "OWNER"}],
                             "type": "USER"},
                            {"preferredMemberKey": {"id": "sub@a.test"}, "type": "GROUP"}]}
    m._ci = lambda person: _CI(person, people[person], members, refuse=refusers.get(person, False))
    return m


def test_groups_are_found_through_their_signed_in_members_and_read_as_them(db, settings, monkeypatch):
    import main
    sales = {"groupKey": {"id": "Sales@a.test"}, "displayName": "Sales", "group": "groups/1", "description": "Sales team"}
    monkeypatch.setattr(oauth_store, "signed_in", lambda d: ["ann@a.test", "bob@a.test", "cy@a.test"])
    refusers = {"cy@a.test": (403, "insufficientPermissions")}
    m = _mig(db, settings, {"ann@a.test": [sales], "bob@a.test": [sales], "cy@a.test": []}, refusers)
    assert m.read_groups("source") == [{"email": "sales@a.test", "name": "Sales", "description": "Sales team"}]
    assert m._readers["sales@a.test"] == ("ann@a.test", "groups/1")
    assert m.read_members("source", "sales@a.test") == [
        {"email": "ann@a.test", "role": "OWNER", "type": "USER"},
        {"email": "sub@a.test", "role": "MEMBER", "type": "GROUP"}]
    # Cy unticked the Groups permission: skipped by name, the pass goes on.
    of = lambda who: (db.get_audit("groups", f"groups-of:{who}@a.test", "group") or {"status": ""})["status"]      # noqa: E731
    assert of("cy") == "SKIPPED" and not main._groups_due(db)
    # Google does not answer for Bob: no refusal of his, and the next catch-up asks again (lesson 308). Ann signs out meanwhile.
    refusers["bob@a.test"] = (503, "backendError")
    m.read_groups("source")
    assert of("bob") == "FAILED" and of("cy") == "SKIPPED" and main._groups_due(db)
    refusers.clear()
    monkeypatch.setattr(oauth_store, "signed_in", lambda d: ["bob@a.test"])
    assert m.read_groups("source") and m._readers["sales@a.test"][0] == "bob@a.test"
    assert of("bob") == of("cy") == ""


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


def test_a_group_shared_with_is_compared_as_somebody_who_is_in_it(db, settings, monkeypatch):
    """The repair of a file's shares asked the administrator who is in the old group, and named the missing setting (lesson 287)."""
    import finding_repairs
    from db import bulk_seed_identities
    settings.source_auth, settings.user_token_dir = "user", "/x"
    src, tgt = settings.source_domain, settings.target_domain
    bulk_seed_identities(db, [(f"ann@{src}", f"ann@{tgt}")])
    monkeypatch.setattr(oauth_store, "signed_in", lambda d: [f"ann@{src}"])
    mine = {"groupKey": {"id": f"sales@{src}"}, "displayName": "Sales", "group": "groups/1"}
    monkeypatch.setattr(groups_engine.GroupMigrator, "_ci", lambda self, person: _CI(person, [mine], {
        "groups/1": [{"preferredMemberKey": {"id": f"ann@{src}"}, "roles": [{"name": "OWNER"}], "type": "USER"}]}))
    there = types.SimpleNamespace(
        groups=lambda: types.SimpleNamespace(get=lambda groupKey: _Call({"email": groupKey})),
        members=lambda: types.SimpleNamespace(list=lambda groupKey, maxResults, pageToken: _Call(
            {"members": [{"email": f"ann@{tgt}", "role": "OWNER"}]})))
    auth = types.SimpleNamespace(directory=lambda tenant, groups=False: there)
    left = lambda who: finding_repairs._find_groups(auth, db, settings, [{"type": "group", "emailAddress": f"{who}@{src}"}])      # noqa: E731
    assert left("sales") == "" and db.target_for_source_id(f"sales@{src}", ("group",)) == f"sales@{tgt}"
    assert "nobody who signed in is in it" in left("board")
