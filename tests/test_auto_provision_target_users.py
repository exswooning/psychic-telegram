"""
tests/test_auto_provision_target_users.py
==========================================
A fresh target tenant has nothing but the admin. Before this, `migrate`
assumed every identity_map row already had a real target account and found
out otherwise the hard way: 299 of 300 mapped users failed on every single
service with `invalid_grant: Invalid email or User ID` -- Google rejecting
an impersonation subject that was never created. That read as a broken
migration; it was a missing-provisioning step, and `provision-users`
already existed to do it but nothing ever called it automatically.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import provision
import main


class _Settings:
    def __init__(self, auto_provision_users=True, dry_run=False,
                target_domain="target.example"):
        self.auto_provision_users = auto_provision_users
        self.dry_run = dry_run
        self.target_domain = target_domain


class _FakeAuth:
    def __init__(self):
        self.directory_calls: list[tuple[str, bool]] = []

    def directory(self, tenant, writable=False):
        self.directory_calls.append((tenant, writable))
        return object()

    def verify_delegation(self, tenant, user):
        return True, "ok"


class TestAutoProvisioningTargetUsers:
    def test_creates_missing_target_accounts_before_migrating(self, monkeypatch):
        """Source-backed now (user_profiles.sync_profiles): created with the source's
        own name, then waited on until usable, before any data moves."""
        import user_profiles
        asked, waited = [], []

        def fake_sync(auth, db, settings, pairs, apply=False, create_missing=False, catch_up=False, progress=print):
            asked.append((list(pairs), apply, create_missing))
            return {"created": [(t, "pw") for _, t in pairs], "existing": [], "failed": []}

        monkeypatch.setattr(user_profiles, "sync_profiles", fake_sync)
        monkeypatch.setattr(main, "_wait_until_usable", lambda auth, emails, **k: waited.append(list(emails)))
        monkeypatch.setattr(main, "_license_run_accounts", lambda settings, emails, db=None: [])
        pairs = [("a@source.example", "a@target.example"),
                 ("b@source.example", "b@target.example")]

        assert main._ensure_target_accounts(_FakeAuth(), _Settings(), pairs, db=object()) == set()

        assert asked == [(pairs, True, True)]
        assert waited == [["a@target.example", "b@target.example"]]

    def test_a_dry_run_creates_nothing(self, monkeypatch):
        monkeypatch.setattr(provision, "ensure_users",
                           lambda *a, **k: (_ for _ in ()).throw(
                               AssertionError("should never be called")))
        auth = _FakeAuth()

        main._ensure_target_accounts(
            auth, _Settings(dry_run=True), [("a@source.example", "a@target.example")])

        assert auth.directory_calls == []

    def test_the_escape_hatch_disables_it_entirely(self, monkeypatch):
        """A tenant provisioning through its own IdP wants a gap in
        identity_map to fail loudly, not get an account created for it."""
        monkeypatch.setattr(provision, "ensure_users",
                           lambda *a, **k: (_ for _ in ()).throw(
                               AssertionError("should never be called")))
        auth = _FakeAuth()

        main._ensure_target_accounts(
            auth, _Settings(auto_provision_users=False),
            [("a@source.example", "a@target.example")])

        assert auth.directory_calls == []

    def test_addresses_outside_the_target_domain_are_never_auto_created(self, monkeypatch):
        """A typo or a stray consolidation mapping must not create an
        account in a domain nobody asked this run to provision."""
        import pytest
        import user_profiles
        seen: list[str] = []
        monkeypatch.setattr(provision, "ensure_users",
                            lambda *a, **k: seen.append("called") or {"created": [], "failed": []})
        st = _Settings()
        st.source_domain = "source.example"
        with pytest.raises(ValueError, match="outside the configured"):
            user_profiles.validate_pairs([("a@source.example", "a@somewhere-else.example")], st)
        assert seen == []

    def test_a_provisioning_failure_does_not_cancel_the_run(self, monkeypatch):
        """run_batch must still migrate whatever DOES have a real account;
        this is exercised at the run_batch level, not just the helper."""
        class FakeDB:
            def all_identities(self):
                return [{"entity_type": "user", "source_email": "a@source.example",
                        "target_email": "a@target.example", "status": "PENDING"}]

            def services_done(self, u):
                return set()

        monkeypatch.setattr(main, "_coordination_enabled", lambda: False)
        monkeypatch.setattr(main, "_warn_if_ledger_is_stale", lambda *a, **k: None)

        def boom(auth, settings, pairs):
            raise RuntimeError("directory API is down")

        monkeypatch.setattr(main, "_ensure_target_accounts", boom)

        migrated: list[str] = []

        def fake_migrate(auth, db, settings, s, t, services, delta, days):
            migrated.append(s)
            return {"source": s, "status": "DONE"}

        monkeypatch.setattr(main, "migrate_user", fake_migrate)

        class S:
            user_workers = 4
            account_id = 7
            dry_run = False

        out = main.run_batch(None, FakeDB(), S(), {"gmail"},
                             delta=False, delta_days=0)

        assert migrated == ["a@source.example"]
        assert len(out) == 1


def test_a_profile_that_could_not_be_reconciled_still_migrates(monkeypatch):
    """Reported, not blocked (the operator's rule, 2026-10-23): live, admin@mdharan's
    name would not take, and blocking would have held its data back for good."""
    class FakeDB:
        def all_identities(self):
            return [{"entity_type": "user", "source_email": "a@source.example",
                     "target_email": "a@target.example", "status": "PENDING"}]

        def services_done(self, u):
            return set()

        def set_identity_status(self, *a):
            raise AssertionError("a profile finding must not block the user")

    monkeypatch.setattr(main, "_coordination_enabled", lambda: False)
    monkeypatch.setattr(main, "_warn_if_ledger_is_stale", lambda *a, **k: None)
    monkeypatch.setattr(main, "_ensure_target_accounts", lambda *a, **k: {"a@source.example"})
    migrated = []
    monkeypatch.setattr(main, "migrate_user", lambda auth, db, st, s, *a, **k:
                        migrated.append(s) or {"source": s, "status": "DONE"})

    class S:
        user_workers, account_id, dry_run = 2, 7, False
    main.run_batch(None, FakeDB(), S(), {"gmail"}, delta=False, delta_days=0)
    assert migrated == ["a@source.example"]


LONG = "Maximilian " * 8


@pytest.mark.parametrize("said, wanted", [
    ("Ann Marie Shah", [("Ann Marie", "Shah")]),
    ("Ben", [("Ben", "."), ("Ben", "User")]),                                  # no page of Google's says it takes the first
    (LONG + "Shah", [(LONG[:60], "Shah")]),
    ("ann.shah@old.example", [("Ann", "Shah")]), ("", [("Ann", "Shah")]), (None, [("Ann", "Shah")]),
])
def test_without_an_administrator_an_account_is_named_as_its_owner_is(said, wanted):
    """Lesson 271: nobody can read the old directory on this route; their own sign-in says what they are called."""
    import user_profiles
    get = lambda fields: SimpleNamespace(execute=lambda num_retries: {"user": {"displayName": said}} if said is not None else {})  # noqa: E731
    auth = SimpleNamespace(source_drive=lambda who: SimpleNamespace(about=lambda: SimpleNamespace(get=get)))
    assert [(n["givenName"], n["familyName"]) for n in user_profiles._own_names(auth, "ann.shah@old.example")] == wanted


def _alone(monkeypatch, db, refused=(), there=(), create=True, apply=True):
    """Accounts for ann, ben and dan, where dan has not signed in. `refused`: last names Google turns down."""
    import user_profiles
    made = []

    def ensure(directory, emails, profiles, require_profiles):
        name = profiles[emails[0]]["name"]
        if name["familyName"] in refused:
            return {"created": [], "existing": [], "failed": [(emails[0], "Invalid Given/Family Name: FamilyName")]}
        made.append((emails[0], name["givenName"], name["familyName"]))
        return {"created": [(emails[0], "pw")], "existing": [], "failed": []}

    def drive(who):
        if who.startswith("dan"):
            raise PermissionError("dan@old.example has not signed in yet")
        said = {"ann": "Ann Shah", "ben": "Ben"}[who.split("@")[0]]
        return SimpleNamespace(about=lambda: SimpleNamespace(get=lambda fields: SimpleNamespace(
            execute=lambda num_retries: {"user": {"displayName": said}})))
    monkeypatch.setattr(provision, "ensure_users", ensure)
    monkeypatch.setattr(provision, "user_exists", lambda directory, email: False)
    monkeypatch.setattr(user_profiles, "read_users", lambda directory, domain: {t: {"name": {"fullName": "x"}} for t in there})
    settings = SimpleNamespace(source_auth="user", source_domain="old.example", target_domain="new.example", account_id=None)
    auth = SimpleNamespace(source_drive=drive, directory=lambda tenant, writable=False: tenant == "target" or pytest.fail("no admin"))
    pairs = [(f"{n}@old.example", f"{n}@new.example") for n in ("ann", "ben", "dan")]
    return user_profiles.sync_profiles(auth, db, settings, pairs, apply=apply, create_missing=create, progress=lambda s: None), made


def test_without_an_administrator_each_who_signed_in_gets_an_account_and_nobody_else(monkeypatch, db):
    """It asked the missing administrator for everybody's profile first, so nobody got an account and nothing was migrated."""
    out, made = _alone(monkeypatch, db, refused=["."])
    assert made == [("ann@new.example", "Ann", "Shah"), ("ben@new.example", "Ben", "User")]
    assert out["failed"] == [("dan@new.example", "dan@old.example has not signed in yet")]      # no licence for somebody unread
    out, made = _alone(monkeypatch, db, there=["ann@new.example", "ben@new.example"])
    assert made == [] and out["existing"] == ["ann@new.example", "ben@new.example"]             # one that is there stays as it is


def test_without_an_administrator_nothing_is_made_by_a_look_or_when_the_names_cannot_go(monkeypatch, db):
    out, made = _alone(monkeypatch, db, apply=False)
    assert made == [] and [t for t, _ in out["created"]] == ["ann@new.example", "ben@new.example"]
    out, made = _alone(monkeypatch, db, create=False)
    assert made == [] and len(out["failed"]) == 3
    out, made = _alone(monkeypatch, db, refused=[".", "User", "Shah"])
    assert made == [] and [t for t, _ in out["failed"]] == ["ann@new.example", "ben@new.example", "dan@new.example"]


def test_a_new_account_gets_its_licence_before_the_long_wait(monkeypatch):
    """One without a licence answers Drive as if its session had ended: ten minutes were waited for what the licence after it
    cured in one (lesson 271)."""
    import user_profiles
    did = []
    monkeypatch.setattr(user_profiles, "sync_profiles", lambda *a, **k: {"created": [(t, "pw") for _, t in a[3]], "existing": [], "failed": []})
    monkeypatch.setattr(user_profiles, "sync_photos", lambda *a, **k: None)
    monkeypatch.setattr(main, "_wait_until_usable", lambda auth, emails, **k: did.append(("wait", list(emails), k)) or emails[1:])
    monkeypatch.setattr(main, "_license_run_accounts", lambda settings, emails, db=None: did.append(("licences", emails)) or [])
    main._ensure_target_accounts(_FakeAuth(), _Settings(), [("a@s.example", "a@t.example"), ("b@s.example", "b@t.example")], db=object())
    both = ["a@t.example", "b@t.example"]
    assert did == [("wait", both, {"timeout_s": 60}), ("licences", both), ("wait", both[1:], {})]
