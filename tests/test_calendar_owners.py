"""A calendar that several people manage comes over once, and an event put on another calendar moves there (lessons 238, 239).

Everybody who manages a calendar sees it as their own (role "owner"): it was made once per manager, each copy going its own
way, and an assistant got a second copy of their manager's whole calendar while losing the access they had to it."""
import itertools

import pytest

import main
import mirror
import verification_coverage
import verify_sample
from calendar_engine import CalendarMigrator
from db import bulk_seed_identities
from finding_repairs import repair_calendar
from migration_acceptance import inventory
from tests.conftest import SRC_USER, TGT_USER

BOB, EVE = "bob@tenanta.com", "eve@tenanta.com"
NEW = {p: p.replace("tenanta", "tenantb") for p in (SRC_USER, BOB, EVE)}
TEAM = "c_team@group.calendar.google.com"


@pytest.fixture
def people(auth, db, settings, identity):
    settings.migrate_calendar_acls = settings.migrate_secondary_calendars = settings.source_read_only = True
    bulk_seed_identities(db, [(BOB, NEW[BOB]), (EVE, NEW[EVE])])
    for n, p in enumerate(NEW):      # Google's ids are nobody else's
        auth.source_calendar(p)._ids, auth.target_calendar(NEW[p])._ids = itertools.count(100 * n), itertools.count(100 * n)

    def go(*who):
        """A run: everybody's calendars, then the calendars they follow."""
        for p in who or (SRC_USER, BOB, EVE):
            CalendarMigrator(auth, db, settings, p, NEW[p]).run()
        main._sync_calendar_subscriptions(db, auth, settings)
    return go


def _team(auth, owner, *managers, **about):
    """One calendar, as its owner and each of its managers list it."""
    s = auth.source_calendar(owner)
    s.add_calendar("Team", TEAM)
    s.calendar_store[TEAM].update({"dataOwner": owner, **about})
    s.add_event_to(TEAM, "Standup", "standup@x")
    for p in (owner, *managers):
        s.add_acl_rule(TEAM, "user", "owner", p)
        m = auth.source_calendar(p)
        m.calendar_store[TEAM], m.cal_events[TEAM], m.acls[TEAM] = s.calendar_store[TEAM], s.cal_events[TEAM], s.acls[TEAM]
    s.acls[TEAM].append({"id": "itself", "scope": {"type": "user", "value": TEAM}, "role": "owner"})      # as Google lists it
    return s


def _rules(auth, person, cal):
    return {r["scope"].get("value"): r["role"] for r in auth.target_calendar(NEW[person]).acls[cal]}


def _made(auth):
    return {p: list(auth.target_calendar(NEW[p]).calendar_store) for p in NEW}


@pytest.mark.parametrize("order", [(SRC_USER, BOB, EVE), (EVE, BOB, SRC_USER)])
def test_a_calendar_several_people_manage_comes_over_once_with_its_owner(auth, db, people, order):
    _team(auth, BOB, SRC_USER, EVE)
    people(*order)
    made = _made(auth)
    [team] = made[BOB]
    assert not made[SRC_USER] and not made[EVE], "a manager got a calendar of their own"
    assert len(auth.target_calendar(NEW[BOB]).cal_events[team]) == 1
    assert _rules(auth, BOB, team) == {TGT_USER: "owner", NEW[EVE]: "owner"}, "they manage it here too"
    assert list(auth.target_calendar(TGT_USER).followed) == list(auth.target_calendar(NEW[EVE]).followed) == [team]
    people()
    assert _made(auth) == made and auth.target_calendar(TGT_USER).call_count("calendarList.insert") == 1


def test_who_no_longer_manages_it_there_no_longer_does_here(auth, people):
    s = _team(auth, BOB, SRC_USER, EVE)
    people()
    [team] = _made(auth)[BOB]
    auth.target_calendar(NEW[BOB]).add_acl_rule(team, "user", "owner", "zoe@tenantb.com")      # given there
    s.acls[TEAM][:] = [r for r in s.acls[TEAM] if r["scope"]["value"] != EVE]
    auth.source_calendar(EVE).calendar_store.clear()
    people()
    assert _rules(auth, BOB, team) == {TGT_USER: "owner", "zoe@tenantb.com": "owner"}


@pytest.mark.parametrize("owner", ["someone@agency.com", ""])
def test_one_whose_owner_does_not_come_over_comes_with_the_first_who_manages_it(auth, people, owner):
    _team(auth, SRC_USER, BOB, dataOwner=owner)
    people(BOB, SRC_USER)
    made = _made(auth)
    [team] = made[BOB]
    assert not made[SRC_USER] and list(auth.target_calendar(TGT_USER).followed) == [team]
    assert _rules(auth, BOB, team) == {TGT_USER: "owner"}


def test_an_assistant_keeps_the_calendar_they_run_and_gets_no_copy_of_it(auth, people):
    boss = auth.source_calendar(BOB)
    boss.add_event("Board meeting")
    boss.add_acl_rule("primary", "user", "owner", BOB)
    boss.add_acl_rule("primary", "user", "owner", SRC_USER)
    auth.source_calendar(SRC_USER).add_calendar("Bob", BOB)
    people()
    assert not _made(auth)[SRC_USER]
    assert _rules(auth, BOB, "primary") == {TGT_USER: "owner"}
    assert list(auth.target_calendar(TGT_USER).followed) == [NEW[BOB]]


def test_a_calendar_of_their_own_never_takes_a_colleagues_for_its_copy(auth, db, people):
    """Both are called Team. Whoever runs a colleague's calendar sees it among their own in the new account: it was taken
    for a copy whose record was lost, and two calendars became one."""
    _team(auth, BOB, SRC_USER)
    people()
    [team] = _made(auth)[BOB]
    auth.target_calendar(TGT_USER).calendar_store[team] = auth.target_calendar(NEW[BOB]).calendar_store[team]
    mine = auth.source_calendar(SRC_USER).add_calendar("Team")
    people()
    assert db.get_target_id(SRC_USER, mine, "calendar") not in (None, team)
    # Nor one a colleague made there themselves.
    auth.target_calendar(TGT_USER).calendar_store["c_new"] = {
        "id": "c_new", "summary": "Sales", "timeZone": "UTC", "accessRole": "owner", "dataOwner": NEW[EVE]}
    sales = auth.source_calendar(SRC_USER).add_calendar("Sales")
    people()
    assert db.get_target_id(SRC_USER, sales, "calendar") not in (None, "c_new")


def test_it_is_followed_once_it_is_here(auth, db, people):
    """The owner's turn comes later (a trial with a few people first): nobody follows the old one meanwhile."""
    _team(auth, BOB, SRC_USER)
    db.conn.execute("UPDATE identity_map SET status='PENDING' WHERE source_email=?", (BOB,))
    people(SRC_USER)
    me = auth.target_calendar(TGT_USER)
    assert not me.calendar_store and not me.followed
    people(BOB)
    assert list(me.followed) == _made(auth)[BOB]


def test_a_room_somebody_follows_is_the_new_room(auth, db, people):
    room = "c_hall@resource.calendar.google.com"
    db.record_mapping("resources", room, "c_new_hall@resource.calendar.google.com", "resource")
    auth.source_calendar(SRC_USER).add_calendar("Hall", room)      # an administrator manages every room
    people(SRC_USER)
    me = auth.target_calendar(TGT_USER)
    assert not me.calendar_store and list(me.followed) == ["c_new_hall@resource.calendar.google.com"]


def _check(auth, db, settings, person):
    v = verify_sample.Verifier(auth, db, settings, person, NEW[person])
    res = v.calendar()
    verification_coverage.calendar(v, res)
    return res


def _shared_lists(auth, *managers):
    """What Google does by itself: a calendar somebody follows or manages stands in their list."""
    for p in managers:
        t = auth.target_calendar(NEW[p])
        for cal, entry in t.followed.items():
            t.calendar_store.setdefault(cal, {"accessRole": "owner", **entry})


def test_the_check_and_the_repair_know_who_manages_it(auth, db, settings, people):
    _team(auth, BOB, SRC_USER)
    people()
    _shared_lists(auth, SRC_USER)
    [team] = _made(auth)[BOB]
    for p in (SRC_USER, BOB):
        res = _check(auth, db, settings, p)
        assert not res["differences"] and not res["notCopied"] and not res["missing"], (p, res)
    # Their access is lost there: until now nothing said so.
    there = auth.target_calendar(NEW[BOB]).acls[team]
    there[:] = [r for r in there if r["scope"]["value"] != TGT_USER]
    res = _check(auth, db, settings, BOB)
    assert [d["scope"] for d in res["differences"]] == ["calendar-acl"] and TGT_USER in res["differences"][0]["diffs"][0]
    out = repair_calendar(auth, db, settings, BOB, res, apply=True)
    assert out["changed"] == 1 and not out["errors"]
    assert _rules(auth, BOB, team) == {TGT_USER: "owner"}
    # The repair gave it, so it also ends here when it ends there.
    db.conn.execute("DELETE FROM audit_log WHERE item_type='calendar_acl' AND error_message=''")
    s = auth.source_calendar(BOB)
    s.acls[TEAM][:] = [r for r in s.acls[TEAM] if r["scope"]["value"] != SRC_USER]
    people()
    assert not _rules(auth, BOB, team)


def test_a_manager_without_an_account_there_does_not_leave_the_check_open(auth, db, settings, people):
    _team(auth, BOB, "former@tenanta.com")
    people()
    res = _check(auth, db, settings, BOB)
    assert not res["differences"] and not res["errors"]
    assert next(c for c in res["checks"] if c["key"].startswith("calendar.acl.c_"))["status"] in ("MATCHED", "EMPTY")


def test_the_list_a_run_checks_itself_against_names_it_once(auth, db, settings, people):
    _team(auth, BOB, SRC_USER, dataOwner="someone@agency.com")
    kinds = lambda p: sorted(k for _s, k, i in inventory(auth, db, settings, p, NEW[p], ["calendar"])[0] if i == TEAM)      # noqa: E731
    before = {p: kinds(p) for p in (BOB, SRC_USER)}
    assert before == {BOB: ["calendar"], SRC_USER: ["calendar_subscription"]}
    people()
    assert {p: kinds(p) for p in before} == before, "what the run did read as a change made by a person"


# -- an event put on another calendar -----------------------------------------------------------------------------------------
def _put(src, eid, frm, to, when="2026-12-31T10:00:00Z"):
    """The person picks another calendar for it: Google lists it there, and as cancelled where it was."""
    for i in [i for i in src._events_of(frm) if i == eid or i.startswith(f"{eid}_")]:
        event = src._events_of(frm)[i]
        src._events_of(to)[i] = {**event, "updated": when}
        event.update(status="cancelled", updated=when)
        src._emark(frm, i); src._emark(to, i)


def _live(svc, cal):
    return {e["summary"] for e in svc._events_of(cal).values() if e["status"] == "confirmed"}


@pytest.mark.parametrize("new_id", [False, True])
@pytest.mark.parametrize("back", [False, True])
def test_an_event_put_on_another_calendar_moves_there(auth, db, settings, people, back, new_id):
    src, tgt = auth.source_calendar(SRC_USER), auth.target_calendar(TGT_USER)
    tgt.new_id_on_move = new_id
    side = src.add_calendar("Side")
    frm, to = (side, "primary") if back else ("primary", side)
    eid = src.add_event_to(side, "Dentist", "dentist@x") if back else src.add_event("Dentist")
    people(SRC_USER)
    there = {"primary": "primary", side: db.get_target_id(SRC_USER, side, "calendar")}
    _put(src, eid, frm, to)
    src._events_of(to)[eid]["summary"] = "Dentist, 3 pm"
    people(SRC_USER)
    assert _live(tgt, there[to]) == {"Dentist, 3 pm"} and not _live(tgt, there[frm]), "it stood on both calendars"
    people(SRC_USER)
    assert tgt.call_count("events.move") == 1
    res = _check(auth, db, settings, SRC_USER)
    assert res["identical"] == 1 and not res["differences"] and not res["missing"] and not res["notCopied"]


def test_a_series_moves_with_its_changed_days(auth, db, people):
    src, tgt = auth.source_calendar(SRC_USER), auth.target_calendar(TGT_USER)
    tgt.new_id_on_move = True
    side = src.add_calendar("Side")
    eid = src.add_event("Weekly", recurrence=["RRULE:FREQ=WEEKLY"])
    day = f"{eid}_20240608T090000Z"
    src.add_event("Weekly, late", recurring_event_id=eid, original_start="2024-06-08T09:00:00Z", event_id=day)
    people(SRC_USER)
    _put(src, eid, "primary", side)
    people(SRC_USER)
    copy = db.get_target_id(SRC_USER, side, "calendar")
    assert _live(tgt, copy) == {"Weekly", "Weekly, late"} and not _live(tgt, "primary")
    ids = {k: v for k, v in db.mapped_ids(SRC_USER, ("event",)).items()}
    assert set(ids) == {f"{side}::{eid}", f"{side}::{day}"} and set(ids.values()) <= set(tgt.cal_events[copy])


def test_an_event_on_two_calendars_stays_on_both(auth, people):
    """One Google id on both: put on the second one as well, not moved."""
    src, tgt = auth.source_calendar(SRC_USER), auth.target_calendar(TGT_USER)
    side = src.add_calendar("Side")
    eid = src.add_event("Fair", ical="fair@x")
    people(SRC_USER)
    src.add_event_to(side, "Fair", "fair@x", event_id=eid)
    people(SRC_USER)
    assert _live(tgt, "primary") == {"Fair"} and [_live(tgt, c) for c in tgt.calendar_store] == [{"Fair"}]
    assert tgt.call_count("events.move") == 0


@pytest.mark.parametrize("used", [False, True])
def test_one_deleted_there_stays_deleted_for_who_works_there(auth, settings, people, used):
    src, tgt = auth.source_calendar(SRC_USER), auth.target_calendar(TGT_USER)
    side = src.add_calendar("Side")
    eid = src.add_event("Dentist")
    people(SRC_USER)
    for e in tgt.store.values():
        e["status"] = "cancelled"
    settings.keep_deletions = used
    _put(src, eid, "primary", side)
    people(SRC_USER)
    [copy] = tgt.calendar_store
    assert _live(tgt, copy) == (set() if used else {"Dentist"}) and not _live(tgt, "primary")


def test_one_google_will_not_move_still_arrives(auth, people):
    src, tgt = auth.source_calendar(SRC_USER), auth.target_calendar(TGT_USER)
    side = src.add_calendar("Side")
    eid = src.add_event("Dentist")
    people(SRC_USER)
    tgt.refuse_moves = True
    _put(src, eid, "primary", side)
    people(SRC_USER)
    [copy] = tgt.calendar_store
    assert _live(tgt, copy) == {"Dentist"}
    assert tgt.call_count("events.delete") == 0, "deleting the first copy could cancel it for its guests"


def test_an_old_calendar_that_cannot_be_read_moves_nothing(auth, db, people):
    src, tgt = auth.source_calendar(SRC_USER), auth.target_calendar(TGT_USER)
    side = src.add_calendar("Side")
    eid = src.add_event("Dentist")
    people(SRC_USER)
    _put(src, eid, "primary", side)
    src.fail_next("events.get", 403, "forbidden")
    people(SRC_USER)
    assert _live(tgt, "primary") == {"Dentist"} and db.get_audit(SRC_USER, eid, "event")["status"] == "FAILED"
    people(SRC_USER)      # tried again
    assert not _live(tgt, "primary") and db.get_audit(SRC_USER, eid, "event")["status"] == "SUCCESS"


def test_the_mirror_does_not_delete_what_it_has_moved(auth, db, settings, people):
    src, tgt = auth.source_calendar(SRC_USER), auth.target_calendar(TGT_USER)
    side = src.add_calendar("Side")
    eid = src.add_event("Dentist")
    people(SRC_USER)
    db.mark_services_done(SRC_USER, ["calendar"])
    db.set_identity_status(SRC_USER, "DONE")
    mirror.Cycle(auth, db, settings, only=[SRC_USER], cap_pct=100).run()
    _put(src, eid, "primary", side)
    mirror.Cycle(auth, db, settings, only=[SRC_USER], cap_pct=100).run()
    [copy] = tgt.calendar_store
    assert _live(tgt, copy) == {"Dentist"} and not _live(tgt, "primary")


def test_the_mirror_leaves_a_colleagues_calendar_to_them(auth, db, settings, people, monkeypatch):
    """Not made for this person, so every cycle read all of their calendars again."""
    _team(auth, BOB, SRC_USER)
    people()
    db.mark_services_done(SRC_USER, ["calendar"])
    db.set_identity_status(SRC_USER, "DONE")
    again = []
    monkeypatch.setattr(CalendarMigrator, "_migrate_secondary_calendars", lambda self, since: again.append(self.source_user))
    mirror.Cycle(auth, db, settings, only=[SRC_USER]).run()
    assert not again


def test_an_update_that_failed_once_is_tried_again(auth, db, people):
    """Of an event copied before each calendar's copy had its own stamp."""
    src, tgt = auth.source_calendar(SRC_USER), auth.target_calendar(TGT_USER)
    eid = src.add_event("Dentist")
    people(SRC_USER)
    db.conn.execute("DELETE FROM event_stamps")
    src.edit_event(eid, summary="Dentist, 3 pm")
    tgt.fail_next("events.patch", 400, "invalid")
    people(SRC_USER)
    assert _live(tgt, "primary") == {"Dentist"}
    people(SRC_USER)
    assert _live(tgt, "primary") == {"Dentist, 3 pm"}
