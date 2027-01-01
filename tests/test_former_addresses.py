"""After a domain switch Google goes on naming somebody by the address they had before: on whatever was shared with them then,
while that address is still an extra one of theirs, and in events made then (lesson 284). A share with the whole company follows
by itself. Seen on designzgenius.com after its switch of 17 Dec 2026: one person's share read as missing and as a stranger's."""
import copy

import pytest

import domain_guard
import verify_sample
from db import bulk_seed_identities
from tests import fakes
from tests.conftest import SRC_USER, TGT_USER
from tests.test_later_changes_follow import BOB, EVE, NEW_BOB, NEW_EVE, colleagues, team  # noqa: F401 - the fixtures
from tests.test_shared_drives_follow import NEW, c, d  # noqa: F401 - the fixtures


def _was(address):
    """An address of the new Workspace as it was before the switch."""
    return address.replace("@tenantb.com", "@new.tenantb.com")


@pytest.fixture
def switched(monkeypatch):
    """Both sides' switches, applied."""
    rows = [{"account_id": 1, "side": side, "from_domain": was, "to_domain": now, "applied_at": "2026-12-17T15:48:25.000Z"}
            for side, was, now in (("source", "tenantb.com", "tenanta.com"), ("target", "new.tenantb.com", "tenantb.com"))]
    monkeypatch.setattr(domain_guard, "renames", lambda: rows)
    return rows


def test_who_somebody_is_since_the_switch(db, switched):
    now = domain_guard.since_switch
    assert now("Ann@New.TenantB.com", "target") == "Ann@tenantb.com"
    assert now("ann@tenantb.com", "target") == "ann@tenantb.com"               # hers: the old Workspace had the domain before
    assert now("ann@tenantb.com", "source") == "ann@tenanta.com"
    switched.append({**switched[1], "from_domain": "tenantb.com", "to_domain": "later.com", "applied_at": None})
    assert now("ann@new.tenantb.com", "target") == "ann@tenantb.com"           # recorded, not done yet
    switched[-1]["applied_at"] = "2027-01-02T00:00:00.000Z"
    assert now("ann@new.tenantb.com", "target") == "ann@later.com"             # another name once more
    assert [now(x, "target") for x in ("", "tenantb", "ann@else.com")] == ["", "tenantb", "ann@else.com"]
    bulk_seed_identities(db, [("ann@tenanta.com", "ann@later.com")])
    assert db.resolve_identity("ann@tenantb.com") == "ann@later.com"           # a guest of an event from before it


def test_a_shared_drive_whose_members_stand_there_by_their_former_address(c, switched, monkeypatch):  # noqa: F811
    """The last catch-up after the switch failed on every shared drive: Bitport's own account "was taken out" of it."""
    for rows in c.tgt.perms.values():
        for p in rows:
            now = p.get("emailAddress") or ""
            if now.endswith("@tenantb.com"):
                p["emailAddress"] = _was(now)
                monkeypatch.setitem(fakes.CALLED, _was(now), now)
    c.go()
    assert not c.failed() and not c.writes() and c.clean() and not c.whole()
    c.src.remove_permission("old", "carol@tenanta.com")
    c.role(c.src, "old", "bob@tenanta.com", "reader")
    c.go()
    there = {p["emailAddress"]: p["role"] for p in c.tgt.perms[c.new()]}
    assert not c.failed() and there[_was(NEW.format("bob"))] == "reader" and _was(NEW.format("carol")) not in there
    assert not {NEW.format("bob"), NEW.format("carol")} & set(there) and c.clean()      # nobody is let in a second time


def test_a_calendar_shared_before_the_switch_goes_on_following(team, auth, db, settings, switched):  # noqa: F811
    old, new, cal, tid, catch_up = team
    for rules in new.acls.values():
        for r in rules:
            r["scope"]["value"] = _was(r["scope"].get("value") or "")
    shares = lambda: {r["scope"]["value"]: r["role"] for r in new.acls[tid] if r["role"] != "owner"}      # noqa: E731
    check = lambda: verify_sample.run(auth, db, settings, [SRC_USER], ("calendar",), progress=lambda *_: None)      # noqa: E731

    def same():
        got = check()["users"][SRC_USER]["calendar"]
        return {x["status"] for x in got["checks"] if x["key"].startswith("calendar.acl.")} == {"MATCHED"}
    before = copy.deepcopy(new.acls)
    catch_up()
    assert new.acls == before and same()
    next(r for r in old.acls[cal] if r["scope"].get("value") == BOB)["role"] = "writer"
    old.acls[cal][:] = [r for r in old.acls[cal] if r["scope"].get("value") != EVE]
    catch_up()
    assert shares() == {_was(NEW_BOB): "writer"} and same()


def test_the_guests_of_a_meeting_from_before_the_switch(switched):
    """Half way through a switch the event names everybody by the address they had: each meeting read as changed."""
    said = {"summary": "Plan", "start": {"date": "2027-01-05"}, "end": {"date": "2027-01-06"}}
    guest = lambda who, answer: {"email": who, "responseStatus": answer}      # noqa: E731
    translate = {BOB: NEW_BOB, EVE: NEW_EVE}.get
    old = {**said, "attendees": [guest(BOB, "accepted"), guest(EVE, "declined")]}
    new = {**said, "attendees": [guest(_was(NEW_BOB), "accepted"), guest(_was(NEW_EVE), "declined")]}
    notes = []
    assert verify_sample.compare_event(old, new, translate, notes=notes) == [] and not notes
    new["attendees"][1]["responseStatus"] = "accepted"
    verify_sample.compare_event(old, new, translate, notes=notes)
    assert "answer" in " ".join(notes)
    from calendar_engine import _answers, googles_own
    assert _answers(new["attendees"]) == {NEW_BOB: "accepted", NEW_EVE: "accepted"}
    assert googles_own({"role": "owner", "scope": {"type": "user", "value": _was(TGT_USER)}}, TGT_USER)
