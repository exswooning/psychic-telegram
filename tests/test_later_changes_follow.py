"""What people go on changing in the old account after the migration follows into the new one (lessons 235 to 237, 240).

A catch-up brought new items and edited ones. It left out a label's new name, a deleted filter, who may no longer read the
mailbox, a calendar's name and shares, a contact's labels and stars, and a task put in another list. Where somebody works in
the new account already, what they changed there stays."""
import base64
import io
import urllib.request

import pytest

import audit_retention
import reset_drive_ledger
import tally
import verify_sample
from calendar_engine import CalendarMigrator
from contacts_engine import OTHER_GROUP, ContactsMigrator
from db import bulk_seed_identities
from drive_engine import DriveMigrator
from finding_repairs import repair_tasks
from gmail_engine import GmailMigrator
from tasks_engine import TasksMigrator
from tests.conftest import SRC_USER, TGT_USER

BOB, EVE = "bob@tenanta.com", "eve@tenanta.com"
NEW_BOB, NEW_EVE, ZOE = "bob@tenantb.com", "eve@tenantb.com", "zoe@tenantb.com"
STARRED = "contactGroups/starred"      # both accounts have it
RED, BLUE = ({"backgroundColor": c, "textColor": "#ffffff"} for c in ("#fb4c2f", "#4986e7"))
in_use = pytest.mark.parametrize("used", [False, True], ids=["nobody there", "in use"])


@pytest.fixture(autouse=True)
def colleagues(db, identity):
    bulk_seed_identities(db, [(BOB, NEW_BOB), (EVE, NEW_EVE)])


def _long_ago(db):
    """Everything Bitport wrote so far, it wrote on 1 December."""
    db.conn.execute("UPDATE audit_log SET timestamp='2026-12-01T00:00:00+00:00'")
    db.conn.commit()


# -- mail ---------------------------------------------------------------------
@pytest.fixture
def mail(auth, db, settings):
    return auth.source_gmail(SRC_USER), auth.target_gmail(TGT_USER), \
        lambda: GmailMigrator(auth, db, settings, SRC_USER, TGT_USER).run_settings()


def _labels(svc):
    return {l["name"]: l for l in svc.labels if l["type"] == "user"}


@in_use
def test_a_label_given_another_name_or_colour(mail, settings, used):
    old, new, catch_up = mail
    old.add_user_label("Work", RED), old.add_user_label("Home")
    catch_up()
    first = {name: l["id"] for name, l in _labels(new).items()}
    settings.keep_deletions = used
    _labels(old)["Work"].update(name="Projects", color=BLUE)
    _labels(new)["Home"]["name"] = "House"      # the person's own, whatever happens to the old one
    _labels(old)["Home"]["name"] = "Family"
    old.add_user_label("Work")      # a new label, with the name the first has just given up
    assert catch_up()["labels_followed"] == 1
    now = _labels(new)
    assert sorted(now) == ["House", "Projects", "Work"]
    assert (now["Projects"]["id"], now["Projects"]["color"], now["House"]["id"]) == (first["Work"], BLUE, first["Home"])
    assert "labels_followed" not in catch_up()


@in_use
def test_a_label_hidden_in_the_old_mailbox_is_hidden_in_the_new_one(mail, db, settings, used):
    """Every label was made visible until lesson 265. One migrated before is put right once, where nobody works there yet."""
    old, new, catch_up = mail
    work = old.add_user_label("Work")
    hidden = {"labelListVisibility": "labelHide", "messageListVisibility": "hide"}
    next(l for l in old.labels if l["id"] == work).update(hidden)
    shown = lambda: {k: _labels(new)["Work"].get(k) for k in hidden}
    catch_up()
    assert shown() == hidden
    _labels(new)["Work"].update(labelListVisibility="labelShow", messageListVisibility="show")      # as an earlier version left it
    db.setting_forgotten(SRC_USER, f"gmail:label_shown:{work}")
    settings.keep_deletions = used
    catch_up()
    assert (shown() == hidden) is not used


def test_a_dry_run_makes_no_label(mail, settings):
    old, new, catch_up = mail
    old.add_user_label("Work")
    settings.dry_run = True
    catch_up()
    assert not _labels(new)


@in_use
def test_a_filter_changed_or_deleted(mail, db, settings, used):
    old, new, catch_up = mail
    away = {"removeLabelIds": ["INBOX"]}
    changed, ended = old.add_filter({"from": "a@x.example"}, away), old.add_filter({"from": "b@x.example"}, away)
    new.add_filter({"from": "own@x.example"}, away)
    catch_up()
    settings.keep_deletions = used
    old.filters = [f for f in old.filters if f["id"] not in (changed, ended)]
    old.add_filter({"from": "a2@x.example"}, away)      # Gmail's own edit of a filter: another one in its place
    catch_up()
    assert sorted(f["criteria"]["from"] for f in new.filters) == ["a2@x.example", "own@x.example"]
    row = db.get_audit(SRC_USER, ended, "filter")
    assert row["status"] == "REMOVED_ON_SOURCE" and "b@x.example" in row["error_message"], "nobody could make it again"


@in_use
def test_who_may_no_longer_read_the_mailbox(mail, settings, used):
    old, new, catch_up = mail
    old.mailbox_delegates = [{"delegateEmail": BOB}, {"delegateEmail": EVE}]
    catch_up()
    settings.keep_deletions = used
    new.mailbox_delegates.append({"delegateEmail": ZOE})      # let in by the person themselves
    old.mailbox_delegates = [{"delegateEmail": EVE}]
    catch_up()
    may_read = lambda: sorted(d["delegateEmail"] for d in new.mailbox_delegates)
    assert may_read() == [NEW_EVE, ZOE]
    old.mailbox_delegates.append({"delegateEmail": BOB})
    catch_up()
    assert may_read() == [NEW_BOB, NEW_EVE, ZOE]


def test_an_auto_reply_changed_and_then_switched_off(mail):
    old, new, catch_up = mail
    on = lambda text: {"enableAutoReply": True, "responseSubject": text}
    old.vacation_settings = on("Away")
    catch_up()
    old.vacation_settings = {**on("Away till Monday"), "enableAutoReply": False}      # between two passes
    catch_up()
    assert new.vacation_settings == {**on("Away"), "enableAutoReply": False}
    old.vacation_settings = on("Away again")
    catch_up()
    new.vacation_settings = on("My own words")
    old.vacation_settings = {**on("Away, really"), "enableAutoReply": False}
    catch_up()
    assert new.vacation_settings == on("My own words")


# -- calendars ----------------------------------------------------------------
@pytest.fixture
def team(auth, db, settings):
    """A calendar two colleagues may see, migrated; and a catch-up."""
    settings.migrate_calendar_acls = settings.migrate_secondary_calendars = True
    old, new = auth.source_calendar(SRC_USER), auth.target_calendar(TGT_USER)
    cal = old.add_calendar("Team", "team@group.calendar.google.com")
    old.add_acl_rule(cal, "user", "reader", BOB), old.add_acl_rule(cal, "user", "writer", EVE)
    old.add_acl_rule("primary", "user", "reader", BOB)

    def catch_up():
        return CalendarMigrator(auth, db, settings, SRC_USER, TGT_USER).run()
    catch_up()
    return old, new, cal, db.get_target_id(SRC_USER, cal, "calendar"), catch_up


def _shares(svc, cal):
    return {r["scope"].get("value"): r["role"] for r in svc.acls[cal] if r["role"] != "owner"}


@in_use
def test_a_calendar_switched_off_or_on_in_the_list_follows(team, settings, used):
    """Google leaves out what is off, and a patch keeps what it does not name: a calendar hidden in the old account was
    hidden in the new one, and stayed so when it was shown again (lesson 265)."""
    old, new, cal, copy, catch_up = team
    old.list_settings[cal] = {"hidden": True, "summaryOverride": "My team"}
    catch_up()
    assert {**old.list_settings[cal], **new.list_settings[copy]} == new.list_settings[copy]
    settings.keep_deletions = used
    old.list_settings[cal] = {"selected": False}
    catch_up()
    there = new.calendarList()._get(copy)
    assert [k in there for k in ("hidden", "summaryOverride", "selected")] == [used] * 3, "where somebody works there, it is theirs"


def test_a_copy_google_did_not_show_for_a_moment_still_gets_its_new_guest(team, settings):
    """Lesson 309: unread, it was taken for a copy without guests or a Meet link. The new guest never came."""
    old, new, _, _, catch_up = team
    bob = {"email": BOB, "responseStatus": "accepted"}
    plan = old.add_event("Plan", ical="plan@google.com", attendees=[bob])
    catch_up()
    copy = next(e for e in new.store.values() if e["iCalUID"] == "plan@google.com")
    copy["conferenceData"] = meet = {"conferenceId": "abc-defg-hij"}
    guests = lambda: {a["email"] for e in new.store.values() if e["iCalUID"] == "plan@google.com" for a in e["attendees"]}      # noqa: E731
    old.edit_event(plan, attendees=[bob, {"email": EVE, "responseStatus": "needsAction"}])
    new.fail_next("events.get", 503, "backendError", settings.max_retries + 1)
    catch_up()
    assert guests() == {NEW_BOB}      # nothing on a guess
    catch_up()
    assert guests() == {NEW_BOB, NEW_EVE}
    assert next(e for e in new.store.values() if e["iCalUID"] == "plan@google.com")["conferenceData"] == meet


def test_a_calendar_that_becomes_theirs_later_brings_its_older_events(team, auth, db, settings):
    """A catch-up asks for what changed since the last one. Of a calendar it had not seen before, that left out every older
    event (lesson 265)."""
    old, new, *_ = team
    cal = old.add_calendar("Projects", access_role="reader")
    old.add_event_to(cal, "Kick-off", ical="k@tenanta.com")      # last changed in 2024
    catch_up = lambda: CalendarMigrator(auth, db, settings, SRC_USER, TGT_USER).run(delta=True, updated_min="2026-12-01T00:00:00Z")
    catch_up()
    assert not db.get_target_id(SRC_USER, cal, "calendar")
    old.calendar_store[cal]["accessRole"] = "owner"
    catch_up()
    assert [e["summary"] for e in new.cal_events[db.get_target_id(SRC_USER, cal, "calendar")].values()] == ["Kick-off"]


@in_use
def test_a_calendars_name_and_who_it_is_shared_with(team, settings, used):
    old, new, cal, copy, catch_up = team
    assert _shares(new, copy) == {NEW_BOB: "reader", NEW_EVE: "writer"}
    settings.keep_deletions = used
    old.calendar_store[cal].update(summary="Team 2027", description="Plans")
    old.acls[cal][:] = [r for r in old.acls[cal] if r["scope"].get("value") != EVE]
    for rules in (old.acls[cal], old.acls["primary"]):
        next(r for r in rules if r["scope"].get("value") == BOB)["role"] = "writer"
    new.add_acl_rule(copy, "user", "reader", ZOE)      # given by the person themselves
    catch_up()
    assert (new.calendar_store[copy]["summary"], new.calendar_store[copy]["description"]) == ("Team 2027", "Plans")
    assert _shares(new, copy) == {NEW_BOB: "writer", ZOE: "reader"}
    assert _shares(new, "primary") == {NEW_BOB: "writer"}
    assert all(not kw["sendNotifications"] for m in ("acl.insert", "acl.patch") for kw in new.calls_to(m)), "somebody was emailed"


def test_a_calendar_changed_by_who_works_with_it_here_stays(team, settings):
    old, new, cal, copy, catch_up = team
    settings.keep_deletions = True
    new.calendar_store[copy]["summary"] = "Our plans"
    new.acls[copy][:] = [r for r in new.acls[copy] if r["scope"].get("value") != NEW_BOB]
    next(r for r in new.acls[copy] if r["scope"].get("value") == NEW_EVE)["role"] = "reader"
    old.calendar_store[cal]["summary"] = "Team 2027"
    for r in old.acls[cal]:
        r["role"] = {"reader": "writer", "writer": "freeBusyReader"}.get(r["role"], r["role"])
    catch_up()
    assert new.calendar_store[copy]["summary"] == "Our plans" and _shares(new, copy) == {NEW_EVE: "reader"}


# -- who is gone from the old Workspace ----------------------------------------
@in_use
@pytest.mark.parametrize("gone", [True, False], ids=["their old account is deleted", "somebody ended it"])
def test_a_deleted_old_account_costs_nobody_their_access(mail, team, auth, db, settings, quota, used, gone):
    """After a domain switch a client deletes its old accounts, and Google then names them on nothing in the old Workspace
    any more. That read as the end of every share, and took the access of whoever works in the new one (lesson 246)."""
    (box, new_box, mailbox), (cals, new_cals, cal, copy, calendars) = mail, team
    files, new_files = auth.source_drive(SRC_USER), auth.target_drive(TGT_USER)
    plan = files.add_binary("plan.pdf")
    share = files.add_permission(plan, "user", "writer", email=BOB)
    box.mailbox_delegates = [{"delegateEmail": BOB}]

    def catch_up(delta=True):
        mailbox(), calendars()
        DriveMigrator(auth, db, settings, SRC_USER, TGT_USER, quota).run(delta=delta)
        return [NEW_BOB in who for who in (
            [p.get("emailAddress") for p in new_files.perms[db.get_target_id(SRC_USER, plan, "file")]],
            _shares(new_cals, copy), _shares(new_cals, "primary"), [d["delegateEmail"] for d in new_box.mailbox_delegates])]
    assert catch_up(delta=False) == [True] * 4
    settings.keep_deletions = used
    files.perms[plan].remove(share)
    box.mailbox_delegates.clear()
    for rules in cals.acls.values():
        rules[:] = [r for r in rules if r["scope"].get("value") != BOB]
    if gone:
        auth.gone_accounts.add(BOB)
    assert catch_up() == catch_up() == [gone] * 4
    check = verify_sample.run(auth, db, settings, [SRC_USER], ("drive", "calendar"), progress=lambda *_: None)
    said = [d for r in check["users"][SRC_USER].values() for f in r["differences"] for d in f["diffs"]]
    assert not [d for d in said if "grant" in d], "access that is right was named a fault"


# -- contacts -----------------------------------------------------------------
@pytest.fixture
def people(auth, db, settings):
    return auth.source_people(SRC_USER), auth.target_people(TGT_USER), \
        lambda: ContactsMigrator(auth, db, settings, SRC_USER, TGT_USER).run()


def _label(contact, *groups):
    contact["memberships"] = [{"contactGroupMembership": {"contactGroupResourceName": g}} for g in groups]


def _carried(svc, name):
    """The names of the labels on this contact, in the new account."""
    rn = next(r for r, c in svc.contacts.items() if c["names"][0]["displayName"] == name)
    return sorted((svc.groups.get(g) or {"name": g}).get("name") for g, m in svc.group_members.items() if rn in m)


@in_use
def test_a_contacts_labels_and_its_star(people, settings, used):
    old, new, catch_up = people
    friends, work = old.add_group("Friends"), old.add_group("Work")
    bob, sue = old.add_contact("Bob", "bob@x.example", [friends, STARRED]), old.add_contact("Sue", "sue@x.example", [work])
    catch_up()
    assert (_carried(new, "Bob"), _carried(new, "Sue")) == (["Friends", STARRED], ["Work"])
    settings.keep_deletions = used
    own = new.add_group("Own")
    new.contactGroups().modify(resourceName=own, body={"resourceNamesToAdd": list(new.contacts)}).execute()
    _label(old.contacts[bob], work, STARRED), _label(old.contacts[sue], work, STARRED)
    old.groups[work]["name"] = "Colleagues"
    old.add_group("Work"), old.add_contact("Ann", "ann@x.example", [friends])
    calls = len(new.calls_to("contactGroups.members.modify"))
    catch_up()
    assert _carried(new, "Bob") == _carried(new, "Sue") == ["Colleagues", "Own", STARRED]
    assert _carried(new, "Ann") == ["Friends"]
    assert sorted(g["name"] for g in new.groups.values()) == ["Colleagues", "Friends", "Own", "Work"]
    assert len(new.calls_to("contactGroups.members.modify")) == calls + 3, "one call for each label that changed"
    # What somebody takes off here stays off, unless nobody works here.
    new.contactGroups().modify(resourceName=STARRED, body={"resourceNamesToRemove": list(new.contacts)}).execute()
    catch_up()
    assert (STARRED in _carried(new, "Bob")) is not used


@pytest.mark.parametrize("refused", ["contactGroups.members.modify", "people.connections.list"])
def test_a_label_that_could_not_be_put_on_is_put_on_in_the_next_pass(people, db, settings, refused):
    old, new, catch_up = people
    work, bob = old.add_group("Work"), old.add_contact("Bob", "bob@x.example")
    catch_up()
    db.conn.execute("DELETE FROM mirror_fingerprint")      # carried by a version that kept no note of it
    settings.keep_deletions = True
    _label(old.contacts[bob], work)
    old.add_contact("Sue", "sue@x.example", [work])
    old.add_other("Kim", "kim@x.example"), old.add_other("Bob again", "bob@x.example")      # collected by Gmail
    if refused == "people.connections.list":
        new.fail_after(refused, 1, status=400, reason="invalid")
    new.fail_after(refused, 0, status=400, reason="invalid", times=1 if refused == "people.connections.list" else 2)
    assert catch_up()["failed"] == 2 and _carried(new, "Sue") == []
    stats = catch_up()
    assert _carried(new, "Sue") == ["Work"] and _carried(new, "Kim") == [OTHER_GROUP] and not stats["failed"]
    assert len(new.contacts) == 3, "somebody who was here already was made a second time"
    assert not db.conn.execute("SELECT 1 FROM audit_log WHERE status='FAILED'").fetchone()


def test_a_contact_edited_here_stays_that_way_after_its_label_followed(people, db, settings):
    old, new, catch_up = people
    work, bob = old.add_group("Work"), old.add_contact("Bob", "bob@x.example")
    old.edit_contact(bob, "Bob", updated="2026-11-01T00:00:00Z")
    catch_up()
    _long_ago(db)
    settings.keep_deletions = True
    [copy] = new.contacts
    new.edit_contact(copy, "Robert", updated="2026-12-05T00:00:00Z")
    _label(old.contacts[bob], work)
    catch_up()
    assert _carried(new, "Robert") == ["Work"]
    new.contacts[copy]["metadata"]["sources"][0]["updateTime"] = "2026-12-05T00:00:00Z"
    old.edit_contact(bob, "Bobby")
    catch_up()
    assert new.contacts[copy]["names"][0]["givenName"] == "Robert", "a label Bitport put on hid the person's own edit"


def test_a_contacts_photo(people, monkeypatch):
    old, new, catch_up = people
    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout=0: io.BytesIO(url.encode()))
    bob = old.add_contact("Bob", "bob@x.example")
    old.edit_contact(bob, "Bob", updated="2026-11-01T00:00:00Z")
    catch_up()
    [copy] = new.contacts.values()
    old.contacts[bob]["photos"] = [{"url": "https://photos.example/two"}]
    old.edit_contact(bob, "Bob", updated="2026-11-02T00:00:00Z")
    catch_up()
    assert base64.b64decode(copy["_photoBytes"]) == b"https://photos.example/two=s0"
    old.contacts[bob]["photos"] = [{"url": "https://photos.example/letter", "default": True}]
    old.edit_contact(bob, "Bob", updated="2026-11-03T00:00:00Z")
    catch_up()
    assert "_photoBytes" not in copy


def test_a_contact_and_a_task_whose_update_failed_once_are_tried_again(people, auth, db, settings):
    old, new, catch_up = people
    todo, there = auth.source_tasks(SRC_USER), auth.target_tasks(TGT_USER)
    bob, plans = old.add_contact("Bob", "bob@x.example"), todo.add_list("Plans")
    task = todo.add_task(plans, "Call")
    old.edit_contact(bob, "Bob", updated="2026-11-01T00:00:00Z"), todo.edit_task(plans, task, updated="2026-11-01T00:00:00Z")
    tasks = lambda: TasksMigrator(auth, db, settings, SRC_USER, TGT_USER).run()
    catch_up(), tasks()
    old.edit_contact(bob, "Bobby"), todo.edit_task(plans, task, title="Call Bob")
    new.fail_next("people.updateContact", status=400, reason="invalid"), there.fail_next("tasks.patch", status=400, reason="invalid")
    assert catch_up()["failed"] == tasks()["failed"] == 1
    assert catch_up()["updated"] == tasks()["updated"] == 1
    assert [c["names"][0]["givenName"] for c in new.contacts.values()] == ["Bobby"]
    assert [t["title"] for rows in there.task_store.values() for t in rows] == ["Call Bob"]


# -- to-do lists --------------------------------------------------------------
@pytest.fixture
def todo(auth, db, settings):
    return auth.source_tasks(SRC_USER), auth.target_tasks(TGT_USER), \
        lambda: TasksMigrator(auth, db, settings, SRC_USER, TGT_USER).run()


def _seen(svc):
    """Every list by name, as its person sees it: the tasks from the top, each with the ones under it."""
    return {l["title"]: [(t["title"], [u["title"] for u in svc.in_order(i, t["id"])]) for t in svc.in_order(i)]
            for i, l in svc.lists.items()}


def test_a_list_arrives_in_its_order_and_a_new_task_in_its_place(todo):
    old, new, catch_up = todo
    plans = old.add_list("Plans")
    one, _ = old.add_task(plans, "One"), old.add_task(plans, "Three")
    old.add_task(plans, "One a", parent=one), old.add_task(plans, "One b", parent=one)
    catch_up()
    assert _seen(new) == _seen(old) == {"Plans": [("One", ["One a", "One b"]), ("Three", [])]}
    two = old.add_task(plans, "Two")
    old._put(plans, next(t for t in old.task_store[plans] if t["id"] == two), previous=one)
    catch_up()
    assert _seen(new) == _seen(old) and [t for t, _ in _seen(new)["Plans"]] == ["One", "Two", "Three"]


@in_use
@pytest.mark.parametrize("along", [True, False], ids=["its subtasks go along", "they stay behind"])
def test_a_list_renamed_and_tasks_put_elsewhere(todo, settings, used, along):
    old, new, catch_up = todo
    new.children_follow = along      # Google does not say
    a, b = old.add_list("A"), old.add_list("B")
    trip, _ = old.add_task(b, "Trip"), old.add_task(a, "Rent")
    old.add_task(b, "Tickets", parent=trip)
    hotel = old.add_task(b, "Hotel", parent=trip)
    catch_up()
    settings.keep_deletions = used
    old.lists[b]["title"] = "Holiday"
    old.tasks().move(tasklist=b, task=trip, destinationTasklist=a).execute()
    old.tasks().move(tasklist=a, task=hotel, destinationTasklist=b).execute()      # it stays, no longer under the trip
    catch_up()
    want = {"Holiday": {("Hotel", ())}, "A": {("Trip", ("Tickets",)), ("Rent", ())}}
    seen = {name: {(t, tuple(under)) for t, under in rows} for name, rows in _seen(new).items()}
    assert seen == want
    assert "moved" not in catch_up()


def test_a_task_edited_here_stays_that_way_after_it_was_put_in_another_list(todo, db, settings):
    old, new, catch_up = todo
    a, b = old.add_list("A"), old.add_list("B")
    task = old.add_task(a, "Call")
    old.edit_task(a, task, updated="2026-11-01T00:00:00Z")
    catch_up()
    _long_ago(db)
    settings.keep_deletions = True
    where = {l["title"]: i for i, l in new.lists.items()}
    copy = db.get_target_id(SRC_USER, task, "task")
    new.edit_task(where["A"], copy, title="Call Ann first", updated="2026-12-05T00:00:00Z")
    old.tasks().move(tasklist=a, task=task, destinationTasklist=b).execute()
    assert catch_up()["moved"] == 1 and [t["id"] for t in new.task_store[where["B"]]] == [copy]
    old.edit_task(b, task, title="Call Bob")
    catch_up()
    assert _seen(new)["B"] == [("Call Ann first", [])], "Bitport's own move hid the person's own edit"


def test_a_task_put_in_a_list_deleted_here_stays_where_it_was_and_still_follows(todo, db, settings):
    old, new, catch_up = todo
    a, b = old.add_list("A"), old.add_list("B")
    task = old.add_task(a, "Call")
    old.edit_task(a, task, updated="2026-11-01T00:00:00Z")
    catch_up()
    settings.keep_deletions = True
    gone = db.get_target_id(SRC_USER, b, "task_list")
    new.lists.pop(gone), new.task_store.pop(gone, None)
    old.tasks().move(tasklist=a, task=task, destinationTasklist=b).execute()
    old.edit_task(b, task, title="Call Bob")
    old.add_task(b, "Rent")
    assert not catch_up()["failed"] and _seen(new) == {"A": [("Call Bob", [])]}


@pytest.mark.parametrize("held", [False, True], ids=["empty", "with a task in it"])
def test_the_old_accounts_own_list_goes_into_the_new_accounts_own(todo, db, held):
    """infinexcreation.com's three people each had two "My Tasks": Google's, and the one Bitport had made."""
    old, new, catch_up = todo
    main, own = old.give_main_list(), new.give_main_list()
    second = new.add_list("My Tasks")
    db.record_mapping(SRC_USER, main, second, "task_list")
    if held:
        new.add_task(second, "Theirs")
    catch_up()
    assert list(new.lists) == ([own, second] if held else [own])
    assert db.get_target_id(SRC_USER, main, "task_list") == (second if held else own)
    old.add_task(main, "Later")
    catch_up()
    assert ("Later", []) in [(t["title"], []) for t in new.task_store[second if held else own]]


def test_a_task_assigned_from_a_doc_arrives_and_is_counted(todo):
    old, new, catch_up = todo
    plans = old.add_list("Plans")
    old.edit_task(plans, old.add_task(plans, "Review"), assignmentInfo={"surfaceType": "DOCUMENT"})
    catch_up()
    assert _seen(new) == {"Plans": [("Review", [])]}
    assert tally.count_tasks(old) == tally.count_tasks(new) == 1


def test_a_task_opened_again_loses_its_completion_date(todo):
    old, new, catch_up = todo
    plans = old.add_list("Plans")
    task = old.add_task(plans, "Call", status="completed")
    old.edit_task(plans, task, updated="2026-11-01T00:00:00Z", completed="2026-11-01T00:00:00Z")
    catch_up()
    old.task_store[plans][0].pop("completed")
    old.edit_task(plans, task, status="needsAction")
    catch_up()
    [[copy]] = new.task_store.values()
    assert copy["status"] == "needsAction" and "completed" not in copy


def test_the_check_says_a_task_is_in_another_list_and_the_repair_puts_it_back(todo, auth, db, settings):
    old, new, catch_up = todo
    settings.source_read_only = True
    old.add_task(old.add_list("A"), "Call"), old.add_task(old.add_list("B"), "Rent")
    catch_up()
    a, b = new.lists
    new.tasks().move(tasklist=a, task=new.task_store[a][0]["id"], destinationTasklist=b).execute()
    check = lambda: verify_sample.Verifier(auth, db, settings, SRC_USER, TGT_USER).tasks()
    res = check()
    assert not res["missing"] and [d["diffs"] for d in res["differences"]] == [["in another list than 'A'"]]
    out = repair_tasks(auth, db, settings, SRC_USER, res, apply=True)
    assert out["changed"] == 1 and not out["errors"]
    res = check()
    assert res["identical"] == 2 and not res["differences"]


# -- the records it all rests on ----------------------------------------------
@pytest.mark.parametrize("service, pair", [("contacts", "people"), ("tasks", "todo")])
def test_a_reset_forgets_what_was_carried(service, pair, request, db):
    old, new, catch_up = request.getfixturevalue(pair)
    if service == "contacts":
        old.add_contact("Bob", "bob@x.example", [old.add_group("Friends")])
    else:
        old.add_task(old.add_list("Plans"), "Call")
    catch_up()
    carried = lambda: db.settings_carried(SRC_USER, service)
    assert carried()
    reset_drive_ledger.reset_service_ledger(db, SRC_USER, (service,))
    assert not carried()


def test_the_record_of_who_was_given_access_is_kept(db):
    """Bitport takes away only what it gave, by these records: without one, a share ended there never ended here."""
    db.conn.execute("UPDATE identity_map SET status='DONE'")
    db.log_audit(SRC_USER, f"f1:{BOB}", "acl", "SUCCESS", "role=reader")
    db.log_audit(SRC_USER, "m1", "message", "SUCCESS")
    audit_retention.prune(db, audit_retention.prunable(db), dry_run=False)
    assert db.get_audit(SRC_USER, "m1", "message") is None
    assert db.get_audit(SRC_USER, f"f1:{BOB}", "acl")["error_message"] == "role=reader"
