"""Rooms recreated and mapped; groups and rooms created by the run itself.

A room in a meeting was dropped, because its address is minted per tenant.
MIGRATE_GROUPS did nothing in a run: groups only moved when someone pressed a
separate button, so every grant naming a group reached a target without it.
"""
from __future__ import annotations

import types

import calendar_resources
import main
from tests.conftest import SRC_USER, TGT_USER
from tests.test_migrate_ordered_passes import runner  # noqa: F401 - the fixture


class _Coll:
    def __init__(self, rows, key, made):
        self.rows, self.key, self.made = rows, key, made

    def list(self, customer, pageToken=None):
        return types.SimpleNamespace(execute=lambda: {self.key: list(self.rows)})

    def insert(self, customer, body):
        def run():
            row = dict(body)
            if self.key == "items":
                row["resourceEmail"] = f"c_{body['resourceId']}@resource.calendar.google.com"
            self.rows.append(row)
            self.made.append((self.key, body))
            return row
        return types.SimpleNamespace(execute=run)


class _Tenant:
    def __init__(self, buildings=(), features=(), rooms=()):
        self.made = []
        self.b = _Coll(list(buildings), "buildings", self.made)
        self.f = _Coll(list(features), "features", self.made)
        self.r = _Coll(list(rooms), "items", self.made)

    def resources(self):
        return types.SimpleNamespace(buildings=lambda: self.b, features=lambda: self.f,
                                     calendars=lambda: self.r)


class _Auth:
    def __init__(self, src, tgt):
        self.t = {"source": src, "target": tgt}

    def directory(self, tenant):
        return self.t[tenant]


ROOM = {"resourceId": "r1", "resourceName": "Board Room", "capacity": 12,
        "buildingId": "hq", "floorName": "2",
        "featureInstances": [{"feature": {"name": "Projector"}}],
        "resourceEmail": "c_111@resource.calendar.google.com"}


def test_rooms_are_recreated_after_their_building_and_features(db, settings):
    src = _Tenant(buildings=[{"buildingId": "hq", "buildingName": "HQ", "floorNames": ["1", "2"]}],
                  features=[{"name": "Projector"}], rooms=[ROOM])
    tgt = _Tenant()
    stats = calendar_resources.ResourceMigrator(_Auth(src, tgt), db, settings).migrate()
    assert [k for k, _ in tgt.made] == ["buildings", "features", "items"]
    assert stats["rooms"] == 1 and stats["mapped"] == 1
    assert calendar_resources.resource_target(db, "C_111@resource.calendar.google.com") \
        == "c_r1@resource.calendar.google.com"


def test_a_room_already_on_the_target_is_mapped_not_made_again(db, settings):
    src = _Tenant(rooms=[ROOM])
    tgt = _Tenant(rooms=[{**ROOM, "resourceEmail": "c_999@resource.calendar.google.com"}])
    stats = calendar_resources.ResourceMigrator(_Auth(src, tgt), db, settings).migrate()
    assert tgt.made == [] and stats["mapped"] == 1
    assert calendar_resources.resource_target(db, ROOM["resourceEmail"]) \
        == "c_999@resource.calendar.google.com"


def test_a_mapped_room_stays_in_the_meeting_and_an_unmapped_one_is_dropped(
        auth, db, settings, identity):
    import calendar_engine

    db.record_mapping(calendar_resources.LEDGER_USER, "c_111@resource.calendar.google.com",
                      "c_r1@resource.calendar.google.com", "resource")
    m = calendar_engine.CalendarMigrator(auth, db, settings, SRC_USER, TGT_USER)
    out = m._map_attendees([
        {"email": "c_111@resource.calendar.google.com", "resource": True},
        {"email": "c_222@resource.calendar.google.com", "resource": True}])
    assert out == [{"email": "c_r1@resource.calendar.google.com", "resource": True}]


def test_the_flags_ask_for_their_scopes(settings):
    import config
    settings.migrate_resources = True
    assert config.RESOURCE_READONLY_SCOPE in config.source_scopes(settings)
    assert config.RESOURCE_WRITE_SCOPE in config.target_scopes(settings)
    settings.migrate_resources = False
    assert config.RESOURCE_WRITE_SCOPE not in config.target_scopes(settings)


def test_the_run_creates_groups_and_rooms_first(monkeypatch, db, settings):
    import groups_engine
    seen = []
    monkeypatch.setattr(groups_engine.GroupMigrator, "migrate", lambda self, **k: seen.append("groups"))
    monkeypatch.setattr(calendar_resources.ResourceMigrator, "migrate",
                        lambda self, **k: seen.append("rooms"))
    settings.migrate_groups = settings.migrate_resources = True
    main._before_passes(db, object(), settings, {"drive", "calendar"})
    assert seen == ["groups", "rooms"]
    seen.clear()
    main._before_passes(db, object(), settings, {"drive"})       # no calendar, no rooms
    assert seen == ["groups"]


def test_a_catch_up_brings_a_new_room_and_never_one_removed_since(db, settings):
    src, tgt = _Tenant(rooms=[ROOM]), _Tenant()
    calendar_resources.ResourceMigrator(_Auth(src, tgt), db, settings).migrate()
    tgt.r.rows.clear(), tgt.made.clear()                         # the new Workspace removed it
    again = calendar_resources.ResourceMigrator(_Auth(src, tgt), db, settings)
    assert again.migrate(catch_up=True)["rooms"] == 0 and tgt.made == []
    src.r.rows.append({"resourceId": "r2", "resourceName": "Lab", "resourceEmail": "c_222@resource.calendar.google.com"})
    again.migrate(catch_up=True)
    assert [b["resourceId"] for k, b in tgt.made if k == "items"] == ["r2"]


def test_a_catch_up_brings_groups_and_rooms_once_a_day_and_with_the_last_one(runner, monkeypatch, db, settings):  # noqa: F811
    """Lesson 224: they came with the first run only, so a group or a member added since stayed in the old Workspace."""
    import groups_engine
    seen = []
    monkeypatch.setattr(groups_engine.GroupMigrator, "migrate", lambda self, **k: seen.append(("groups", k)))
    monkeypatch.setattr(calendar_resources.ResourceMigrator, "migrate", lambda self, **k: seen.append(("rooms", k)))
    settings.migrate_groups = settings.migrate_resources = True
    settings.migrate_sso = settings.migrate_shared_contacts = settings.migrate_chat = False
    both = [("groups", {"catch_up": True}), ("rooms", {"catch_up": True})]

    def catch_up(**k):
        seen.clear()
        runner({"drive", "calendar"}, delta=True, **k)
        return seen
    assert catch_up() == both
    assert catch_up(only=["a@source.test"]) == []                # one person's catch-up is not the Workspace's
    db.log_audit(groups_engine.LEDGER_USER, "eng@source.test", "group", "SUCCESS")
    assert catch_up() == []                                      # looked at today
    with db.write() as c:
        c.execute("UPDATE audit_log SET timestamp='2026-12-30T01:00:00Z' WHERE source_user='groups'")
    assert catch_up() == both
    db.log_audit(groups_engine.LEDGER_USER, "eng@source.test", "group", "SUCCESS")
    monkeypatch.setenv("MAIL_GAP_FINAL", "1")                    # after a domain switch: whatever came since
    assert catch_up() == both


def test_a_failed_tenant_step_never_stops_the_run(monkeypatch, db, settings):
    import groups_engine

    def boom(self, **k):
        raise RuntimeError("403")
    monkeypatch.setattr(groups_engine.GroupMigrator, "migrate", boom)
    settings.migrate_groups = True
    main._before_passes(db, object(), settings, {"drive"})      # does not raise


def test_subscriptions_follow_only_the_users_of_the_run(monkeypatch, db, settings):
    import calendar_engine
    from db import bulk_seed_identities

    bulk_seed_identities(db, [("a@s.com", "a@t.com"), ("b@s.com", "b@t.com")])
    seen = []
    monkeypatch.setattr(calendar_engine.CalendarMigrator, "__init__",
                        lambda self, auth, db, settings, s, t: setattr(self, "s", s))
    monkeypatch.setattr(calendar_engine.CalendarMigrator, "sync_subscriptions",
                        lambda self: seen.append(self.s) or 1)
    main._sync_calendar_subscriptions(db, object(), settings, only=["B@s.com"])
    assert seen == ["b@s.com"]


def test_the_one_to_one_check_maps_a_room_guest_the_way_the_engine_does(db):
    """c06's Ward Hall: the target event names the target's room; the check read it as another guest."""
    import verify_sample
    db.record_mapping(calendar_resources.LEDGER_USER, "c_src@resource.calendar.google.com",
                      "c_tgt@resource.calendar.google.com", "resource")
    v = object.__new__(verify_sample.Verifier)
    v.db = db
    assert verify_sample.compare_event(
        {"summary": "s", "attendees": [{"email": "c_src@resource.calendar.google.com"}]},
        {"summary": "s", "attendees": [{"email": "c_tgt@resource.calendar.google.com"}]}, v._translate) == []
