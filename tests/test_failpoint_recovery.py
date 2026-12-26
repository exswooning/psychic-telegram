"""The failpoints no twin can reach, caused here instead (fableplan2 row 3).

Tenant-wide groups, rooms and shared drives run only on a whole-tenant pass, and a move only where the
pair allows it, so the campaign marks their fp:* scenarios "cannot be caused on a twin". Each test arms
the REAL failpoint (failpoints.hit, as BITPORT_FAULT does live), lets it fire -- exit 137 is a
FakeProcessKilled here, since os._exit would end pytest -- then restarts the engine and checks the
target and the ledger end as a clean run's: nothing made twice, nothing left unmapped.
"""
from __future__ import annotations

import pytest

import domain_guard
import failpoints
from tests import fakes
from tests.fakes import FakeProcessKilled
from tests.conftest import SRC_USER, TGT_USER

SANDBOX = "target.test"


@pytest.fixture
def armed(monkeypatch, tmp_path):
    """arm(spec) arms one failpoint for a declared sandbox target; disarm() is the restart without it."""
    monkeypatch.setattr(domain_guard, "revocations", lambda: {SANDBOX: {}})
    monkeypatch.setenv("TARGET_DOMAIN", SANDBOX)
    monkeypatch.setattr(failpoints, "FAULT_FILE", str(tmp_path / "failpoint"))

    def die(code):
        raise FakeProcessKilled(f"exit {code}")
    monkeypatch.setattr(failpoints.os, "_exit", die)

    def arm(spec):
        failpoints._counts.clear()
        monkeypatch.setenv("BITPORT_FAULT", spec)

    def disarm():
        monkeypatch.delenv("BITPORT_FAULT", raising=False)
        failpoints._counts.clear()
    arm.disarm = disarm
    yield arm
    failpoints._counts.clear()


# ---- groups ------------------------------------------------------------------------------------------------
def _groups(settings):
    from tests.test_groups_engine import _DB, _Svc
    settings.target_domain, settings.dry_run = SANDBOX, False
    src = _Svc(groups={"list": [{"email": "eng@source.test", "name": "Engineering"}]},
               members={"eng@source.test": [{"email": "a@source.test", "role": "MEMBER", "type": "USER"}]})
    tgt = _Svc(groups={"list": []}, members={f"eng@{SANDBOX}": []})
    return _DB({"a@source.test": f"a@{SANDBOX}"}), src, tgt


def _clean_groups_ledger(settings):
    from tests.test_groups_engine import _mig
    db, src, tgt = _groups(settings)
    _mig(settings, db, src, tgt).migrate()
    return sorted(set(db.mappings))       # the double appends where the ledger upserts: compare rows, not writes


@pytest.mark.parametrize("point", ["groups.created", "groups.member.created"])
def test_a_group_step_killed_after_its_write_is_finished_by_the_restart_once(settings, armed, point):
    from tests.test_groups_engine import _mig
    clean = _clean_groups_ledger(settings)
    db, src, tgt = _groups(settings)
    armed(f"{point}@1")
    with pytest.raises(FakeProcessKilled):
        _mig(settings, db, src, tgt).migrate()
    landed = tgt.created if point == "groups.created" else tgt.added
    assert len(landed) == 1 and sorted(set(db.mappings)) != clean   # the write landed; its ledger row did not
    armed.disarm()
    _mig(settings, db, src, tgt).migrate()                           # the restart
    assert len(tgt.created) == 1 and len(tgt.added) == 1             # nothing made twice
    assert sorted(set(db.mappings)) == clean


# ---- rooms -------------------------------------------------------------------------------------------------
def _rooms():
    from tests.test_rooms_and_groups_in_run import ROOM, _Tenant
    src = _Tenant(buildings=[{"buildingId": "hq", "buildingName": "HQ", "floorNames": ["1", "2"]}],
                  features=[{"name": "Projector"}], rooms=[ROOM])
    return src, _Tenant()


@pytest.mark.parametrize("point", ["rooms.building.created", "rooms.feature.created", "rooms.room.created"])
def test_a_room_step_killed_after_its_write_is_finished_by_the_restart_once(db, settings, armed, point):
    import calendar_resources
    from tests.test_rooms_and_groups_in_run import ROOM, _Auth
    settings.dry_run = False
    src, tgt = _rooms()
    armed(f"{point}@1")
    with pytest.raises(FakeProcessKilled):
        calendar_resources.ResourceMigrator(_Auth(src, tgt), db, settings).migrate()
    assert calendar_resources.resource_target(db, ROOM["resourceEmail"]) is None      # killed before the mapping
    armed.disarm()
    calendar_resources.ResourceMigrator(_Auth(src, tgt), db, settings).migrate()       # the restart
    assert sorted(k for k, _ in tgt.made) == ["buildings", "features", "items"]       # one of each, never twice
    assert calendar_resources.resource_target(db, ROOM["resourceEmail"]) == "c_r1@resource.calendar.google.com"


# ---- shared drives -----------------------------------------------------------------------------------------
@pytest.fixture
def google_request_ids(monkeypatch):
    """Google refuses a reused create requestId (409 "requestId has already been used"); the fake did not."""
    seen, real = set(), fakes._DriveDrives._create

    def create(self, body, requestId="", **kw):
        if requestId and requestId in seen:
            raise fakes.http_error(409, "duplicate", "requestId has already been used")
        seen.add(requestId)
        return real(self, body, requestId=requestId, **kw)
    monkeypatch.setattr(fakes._DriveDrives, "_create", create)


def _drive_migrator(auth, db, settings):
    import shared_drives
    sd = shared_drives.SharedDriveMigrator(auth, db, settings, SRC_USER, TGT_USER)
    sd.reader_for = lambda *a, **k: SRC_USER
    sd._sync_members = lambda *a, **k: None
    sd._copy_contents = lambda *a, **k: None
    return sd


def _finance(sd):
    return [d for d in sd.tgt.shared_drives.values() if d.get("name") == "Finance"]


def test_a_shared_drive_create_killed_after_it_landed_is_adopted_by_the_restart(
        auth, db, settings, identity, armed, google_request_ids):
    settings.target_domain = SANDBOX
    armed("shareddrive.created@1")
    with pytest.raises(FakeProcessKilled):
        _drive_migrator(auth, db, settings)._migrate_one({"id": "drv-1", "name": "Finance"})
    sd = _drive_migrator(auth, db, settings)
    made = _finance(sd)
    assert len(made) == 1 and db.get_target_id(SRC_USER, "drv-1", "shared_drive") is None
    armed.disarm()
    sd._migrate_one({"id": "drv-1", "name": "Finance"})                                 # the restart
    assert _finance(sd) == made                                                         # not made twice
    assert db.get_target_id(SRC_USER, "drv-1", "shared_drive") == made[0]["id"]


def test_a_shared_drive_create_whose_reply_was_lost_is_adopted_in_the_same_run(
        auth, db, settings, identity, armed, google_request_ids):
    settings.target_domain = SANDBOX
    armed("shareddrive.created@1:lost")
    sd = _drive_migrator(auth, db, settings)
    sd._migrate_one({"id": "drv-1", "name": "Finance"})
    made = _finance(sd)
    assert len(made) == 1                                                               # the resend made none
    assert db.get_target_id(SRC_USER, "drv-1", "shared_drive") == made[0]["id"]


# ---- move mode ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("mode", ["kill", "lost"])
def test_a_move_out_killed_or_lost_after_it_landed_is_placed_once(migrator, auth, db, settings, quota, armed, mode):
    import drive_engine
    from config import MOVE_PENDING
    settings.transfer_mode = "move"
    src, tgt = auth._get("source", "drive", SRC_USER), auth._get("target", "drive", TGT_USER)
    fid = src.add_binary("plan.pdf", data=b"x" * 64)
    armed("drive.moved_out@1" + (":lost" if mode == "lost" else ""))
    if mode == "kill":
        try:
            migrator.run()
        except FakeProcessKilled:
            pass
        assert fid not in src.store and db.get_audit(SRC_USER, fid, "file")["status"] == MOVE_PENDING
        armed.disarm()
        drive_engine.DriveMigrator(auth, db, settings, SRC_USER, TGT_USER, quota).run()   # the restart
    else:
        migrator.run()                    # a lost reply: the retry finds it moved and places it
    assert fid not in src.store
    assert db.get_audit(SRC_USER, fid, "file")["status"] == "SUCCESS"
    assert db.get_target_id(SRC_USER, fid, "file") == fid                                # one id, moved once
    assert tgt.store[fid]["owners"] == [{"emailAddress": TGT_USER}] and tgt.content[fid] == b"x" * 64


# ---- the DMS follow-on -------------------------------------------------------------------------------------
def test_an_api_killed_starting_the_dms_follow_on_starts_none_and_the_next_run_starts_it_once(monkeypatch, armed):
    """fp:followon.dms.start:kill as the campaign defines it: the API dies as it starts the import, comes back, and
    the next clean run's follow-on starts it. Nothing is half-asked of Google, and it is asked once, behind the same
    clean-handoff gate."""
    import accounts_auth
    import api_server
    monkeypatch.setattr(accounts_auth, "get_tenant_config", lambda aid, side: {"domain": SANDBOX})
    asked = []
    monkeypatch.setattr(api_server, "_start_dms",
                        lambda aid, **kw: asked.append((aid, kw.get("require_clean"))) or (True, "started"))
    api_server._EARLY_DMS.discard(5)
    armed("followon.dms.start@1")
    with pytest.raises(FakeProcessKilled):
        api_server._follow_on("dms", 5)
    assert asked == []
    armed.disarm()
    api_server._follow_on("dms", 5)
    assert asked == [(5, True)]


def test_an_api_killed_between_a_clean_exit_and_its_follow_on_starts_it_at_its_next_start_up(monkeypatch, armed):
    """Lesson 129: the waiter freed the slot, deleting the row that held the follow-ons, before it started them, so
    an API that died in that moment lost the import; only the next run's own follow-on started it. Now each one is
    written down before the slot is freed (follow_ons.py) and the next start-up starts what is still owed, once."""
    import accounts_auth
    import api_server
    import follow_ons
    monkeypatch.setattr(accounts_auth, "get_tenant_config", lambda aid, side: {"domain": SANDBOX})
    asked = []
    monkeypatch.setattr(api_server, "_start_dms",
                        lambda aid, **kw: asked.append((aid, kw.get("require_clean"))) or (True, "started"))
    api_server._EARLY_DMS.discard(5)
    earlier = {r["id"] for r in follow_ons.pending()}          # another test's, in this worker's database
    only_mine = lambda: [r for r in real_pending() if r["id"] not in earlier]   # noqa: E731
    real_pending = follow_ons.pending
    owed = api_server._owe(5, "migrate", ["dms"])
    armed("followon.dms.start@1")
    with pytest.raises(FakeProcessKilled):                      # the API dies as it starts the import
        api_server._run_follow_ons(5, "migrate", ["dms"], owed)
    armed.disarm()
    assert asked == [] and [r["kind"] for r in only_mine()] == ["dms"]
    monkeypatch.setattr(follow_ons, "pending", only_mine)
    assert api_server._start_owed_follow_ons() == 1            # the next API process
    assert asked == [(5, True)] and only_mine() == []
    assert api_server._start_owed_follow_ons() == 0 and asked == [(5, True)]
