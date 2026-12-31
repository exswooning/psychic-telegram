"""A catch-up leaves what somebody changed in the new Workspace: a name, a title, a photo, a licence taken away. Until
31 Dec 2026 every catch-up put the old Workspace's back, every half hour for infinexcreation.com (lesson 225)."""
import types

import main
import tenant_inventory
import user_profiles as U
import verification_coverage
from db import bulk_seed_identities
from tests.test_migrate_ordered_passes import runner  # noqa: F401 - the fixture
from tests.test_profile_photos import Dir
from tests.test_profile_read_back_waits import _Auth, _Dir

OLD, NEW = "asha@old.example", "asha@new.example"
ENSURE = main._ensure_run_accounts


def _pair(db, settings):
    settings.source_domain, settings.target_domain = "old.example", "new.example"
    bulk_seed_identities(db, [(OLD, NEW)])
    return {OLD: {"id": "S", "primaryEmail": OLD, "name": {"givenName": "Asha", "familyName": "Rai"}},
            NEW: {"id": "T", "etag": "e", "primaryEmail": NEW, "name": {"givenName": "Asha", "familyName": "User"}}}


def test_a_name_changed_there_stays_and_the_old_sides_new_phone_comes(db, settings, monkeypatch):
    monkeypatch.setattr(U, "_sleep", lambda s: None)
    users = _pair(db, settings)
    auth = _Auth(_Dir(users, stale_reads=0))

    def sync(catch_up=True):
        return U.sync_profiles(auth, db, settings, [(OLD, NEW)], apply=True, catch_up=catch_up,
                               progress=lambda m: None)["profiles"][0]
    theirs = lambda: (users[NEW]["name"]["familyName"], [p["value"] for p in users[NEW].get("phones", [])])      # noqa: E731
    assert sync(catch_up=False)["status"] == "UPDATED" and theirs() == ("Rai", [])
    users[NEW]["name"] = {"givenName": "Asha", "familyName": "Rai Gurung"}
    for _ in range(2):      # and the one after it: what stands there now is not taken for Bitport's own
        row = sync()
        assert (row["status"], row["changedFields"], theirs()) == ("KEPT_THEIR_CHANGE", ["name"], ("Rai Gurung", []))
    users[OLD]["phones"] = [{"value": "+977 1", "type": "work"}]
    row = sync()
    assert (row["status"], row["changedFields"], theirs()) == ("UPDATED", ["phones"], ("Rai Gurung", ["+977 1"]))
    checker = types.SimpleNamespace(auth=_Auth(_Dir(users, 0)), db=db, src_user=OLD, tgt_user=NEW, _x=lambda fn: fn().value)
    monkeypatch.setattr(checker.auth.d, "get", lambda userKey, **k: types.SimpleNamespace(
        execute=lambda: types.SimpleNamespace(value=users[userKey])))
    checker._blank = lambda: {"differences": [], "notes": [], "checked": 0, "identical": 0}
    said = verification_coverage.directory(checker)
    assert said["differences"] == [] and said["identical"] == 1 and "left as it is: name" in said["notes"][0]
    users[OLD]["phones"] = [{"value": "+977 2", "type": "work"}]
    assert "phones" in str(verification_coverage.directory(checker)["differences"])      # the old side's change is one
    assert sync(catch_up=False)["status"] == "UPDATED" and theirs() == ("Rai", ["+977 2"])      # the operator's click


def test_a_photo_is_written_once_until_the_old_account_has_a_new_one(db, settings):
    settings.source_domain, settings.target_domain = "old.example", "new.example"
    src, tgt = Dir({OLD: {"photoData": "AAA"}}), Dir({})
    auth = types.SimpleNamespace(directory=lambda side, writable=False: src if side == "source" else tgt)

    def catch_up():
        U.sync_photos(auth, db, settings, [(OLD, NEW)], apply=True, catch_up=True, progress=lambda *_: None)
        return tgt.photos_[NEW]["photoData"], len(tgt.updates)
    assert catch_up() == ("AAA", 1)
    tgt.photos_[NEW] = {"photoData": "AAA as Google makes it"}
    assert catch_up() == ("AAA as Google makes it", 1)
    tgt.photos_[NEW] = {"photoData": "their own"}
    assert catch_up() == ("their own", 1)
    src.photos_[OLD] = {"photoData": "BBB"}
    assert catch_up() == ("BBB", 2)


def test_a_run_leaves_what_was_changed_there_since(runner, db, settings, monkeypatch):  # noqa: F811
    """The whole way, as a run goes it: a catch-up, and a full run started again for a newcomer."""
    monkeypatch.setattr(U, "_sleep", lambda s: None)
    monkeypatch.setattr(main, "_wait_until_mail", lambda *a, **k: [])
    users = _pair(db, settings)
    settings.auto_provision_users = True
    d, photos = _Dir(users, stale_reads=0), Dir({OLD: {"photoData": "AAA"}})
    d.photos = lambda: photos.users().photos()
    monkeypatch.setattr(main, "_ensure_run_accounts", lambda auth, *a: ENSURE(_Auth(d), *a))
    held, given = {NEW: "1010020027", "admin@new.example": "1010020027"}, []
    monkeypatch.setattr(tenant_inventory, "licenses", lambda s, side: (dict(held), ""))
    monkeypatch.setattr(tenant_inventory, "assign_license", lambda s, side, e, sku: given.append(e) or (True, ""))
    theirs = lambda: (users[NEW]["name"]["familyName"], photos.photos_[NEW]["photoData"], given)      # noqa: E731

    runner({"drive"})
    assert theirs() == ("Rai", "AAA", [])
    db.set_identity_status(OLD, "DONE")
    db.mark_services_done(OLD, ["drive", "gmail"])
    users[NEW]["name"] = {"givenName": "Asha", "familyName": "Rai Gurung"}
    photos.photos_[NEW] = {"photoData": "their own"}
    del held[NEW]
    for delta in (True, True, False):
        runner({"drive"}, delta=delta)
        assert theirs() == ("Rai Gurung", "their own", [])

    # A newcomer in the same full run gets everything, and one who never had a licence gets it in a catch-up.
    late, there = "late@old.example", "late@new.example"
    bulk_seed_identities(db, [(OLD, NEW), (late, there)])
    users[late] = {"id": "S2", "primaryEmail": late, "name": {"givenName": "Late", "familyName": "Comer"}}
    users[there] = {"id": "T2", "etag": "e", "primaryEmail": there, "name": {"givenName": "New", "familyName": "User"}}
    runner({"drive"})
    assert users[there]["name"]["familyName"] == "Comer" and theirs() == ("Rai Gurung", "their own", [there])
    runner({"drive"}, delta=True)
    assert theirs() == ("Rai Gurung", "their own", [there, there])


def test_the_passes_of_a_catch_up_do_not_read_everybody_again(db, settings, monkeypatch):
    bulk_seed_identities(db, [(OLD, NEW)])
    asked = []
    monkeypatch.setattr(main, "_ensure_target_accounts", lambda *a, **k: asked.append(1))
    monkeypatch.setattr(main, "migrate_user", lambda *a, **k: {"source": a[3], "status": "DONE", "services": {}})
    main.run_batch(None, db, settings, {"calendar"}, True, 2)
    assert asked == []
    main.run_batch(None, db, settings, {"calendar"}, False, 0)
    assert asked == [1]
