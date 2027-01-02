"""Once somebody works in their new account, a catch-up and an automatic repair leave what they did there (lesson 210).
Each test does the thing twice: nobody signed in yet (put back, as before) and signed in (it stays)."""
import json

import pytest

import account_in_use
import finding_repairs
import main
import verification_repairs as R
import verify_sample as V
from calendar_engine import CalendarMigrator
from db import bulk_seed_identities, utc_now
from link_rewrite import OLD_LINK, OLD_LINKS_INSIDE
from tests.conftest import SRC_USER, TGT_USER
from tests.test_verification_repairs import blank

ALL = {"drive", "gmail", "calendar", "contacts", "tasks"}


@pytest.fixture
def run(auth, db, settings, identity):
    settings.user_workers = 1
    settings.migrate_contacts = settings.migrate_tasks = settings.migrate_secondary_calendars = True
    settings.migrate_calendar_acls = True
    settings.rewrite_drive_links = False

    def go(delta=True):
        out = main.run_batch(auth, db, settings, ALL, delta, 2 if delta else 0)[0]
        assert out["status"] == "DONE", out
        return out
    return go


def _signs_in(auth, when="2099-01-01T00:00:00.000Z"):
    auth.directory("target").users().patch(userKey=TGT_USER, body={"lastLoginTime": when}).execute()


@pytest.mark.parametrize("used", [False, True])
def test_a_removed_label_contact_and_list_stay_removed(auth, run, used):
    mail, people, tasks = auth.source_gmail(SRC_USER), auth.source_people(SRC_USER), auth.source_tasks(SRC_USER)
    label = mail.add_user_label("Old project")
    mail.add_message(b"Message-ID: <a@t>\r\nSubject: a\r\n\r\nx", labels=["INBOX", label])
    people.add_contact("Asha Rai", email="asha@x.com")
    tasks.add_task(tasks.add_list("Shopping"), "Milk")
    run(delta=False)
    tm, tp, tt = auth.target_gmail(TGT_USER), auth.target_people(TGT_USER), auth.target_tasks(TGT_USER)
    names = lambda: [l["name"] for l in tm.labels if l.get("type") == "user"]      # noqa: E731
    assert names() == ["Old project"] and len(tp.contacts) == len(tt.lists) == 1
    tm.labels[:] = [l for l in tm.labels if l["name"] != "Old project"]
    tp.contacts.clear(); tt.lists.clear(); tt.task_store.clear()
    if used:
        _signs_in(auth)
    mail.add_message(b"Message-ID: <b@t>\r\nSubject: b\r\n\r\ny", labels=["INBOX", label])
    run()
    assert len(tm.messages) == 2                        # new mail still comes, whatever happened to its label
    want = 0 if used else 1
    assert [len(names()), len(tp.contacts), len(tt.lists)] == [want] * 3
    run()
    assert [len(names()), len(tp.contacts), len(tt.lists)] == [want] * 3      # and it stays so


@pytest.mark.parametrize("used", [False, True])
def test_an_edit_made_in_the_new_account_is_not_overwritten(auth, db, run, used):
    src, tgt = auth.source_drive(SRC_USER), auth.target_drive(TGT_USER)
    fid = src.add_binary("plan.pdf", data=b"first")
    run(delta=False)
    tid = db.get_target_id(SRC_USER, fid, "file")
    if used:
        _signs_in(auth)
        tgt.touch(tid, "2099-01-02T00:00:00.000Z", b"theirs")
    src.touch(fid, "2098-01-01T00:00:00.000Z", b"old side")
    run()
    assert tgt.content[tid] == (b"theirs" if used else b"old side")
    import api_server
    assert api_server._uncopyable(db.conn)[0] == int(used)      # named for a person, not lost in silence


def test_an_untouched_copy_still_gets_the_old_accounts_edit(auth, db, run):
    src, tgt = auth.source_drive(SRC_USER), auth.target_drive(TGT_USER)
    fid = src.add_binary("plan.pdf", data=b"first")
    run(delta=False)
    _signs_in(auth)
    src.touch(fid, "2098-01-01T00:00:00.000Z", b"newer")
    run()
    assert tgt.content[db.get_target_id(SRC_USER, fid, "file")] == b"newer"


def test_the_time_google_moves_after_bitports_own_repair_is_not_a_persons_edit(auth, db, run, settings):
    """infinexcreation.com's "Quotation Format": a repair's write put its time to the repair's, minutes after it was put
    back; read as an edit made in the new account, it would hold back the old account's next one (lesson 214)."""
    from drive_engine import DriveMigrator
    from resilience import DailyQuotaGuard
    src, tgt = auth.source_drive(SRC_USER), auth.target_drive(TGT_USER)
    fid = src.add_binary("plan.pdf", data=b"first")
    run(delta=False)
    _signs_in(auth)
    tid = db.get_target_id(SRC_USER, fid, "file")
    with db.write() as conn:                                      # synced this morning, repaired just now
        conn.execute("UPDATE audit_log SET timestamp='2026-01-01T07:46:22Z' WHERE item_id=? AND item_type='file'", (fid,))
    dm = DriveMigrator(auth, db, settings, SRC_USER, TGT_USER, DailyQuotaGuard(db, TGT_USER, 1 << 40))
    repaired = utc_now()
    account_in_use.content_written(db, SRC_USER, fid)
    dm._restore_modified_time(tid, {"id": fid, "modifiedTime": "2026-01-01T06:00:00Z"}, 1, late_bump=True)
    tgt.touch(tid, repaired, b"first")                            # Google's late move, to the repair's own time
    src.touch(fid, "2098-01-01T00:00:00.000Z", b"newer")
    run()
    assert tgt.content[tid] == b"newer"


@pytest.mark.parametrize("theirs", ["edited", "deleted", "untouched"])
def test_a_contact_and_a_task_edited_on_both_sides_keep_the_new_accounts_edit(auth, db, run, theirs):
    people, tasks = auth.source_people(SRC_USER), auth.source_tasks(SRC_USER)
    rid, tl = people.add_contact("Asha", email="asha@x.com"), tasks.add_list("Shopping")
    people.edit_contact(rid, "Asha", updated="2020-01-01T00:00:00Z")
    tid = tasks.add_task(tl, "Milk")
    tasks.edit_task(tl, tid, updated="2020-01-01T00:00:00Z")
    run(delta=False)
    _signs_in(auth)
    tp, tt = auth.target_people(TGT_USER), auth.target_tasks(TGT_USER)
    trid, ttl, ttid = (db.get_target_id(SRC_USER, i, k) for i, k in ((rid, "contact"), (tl, "task_list"), (tid, "task")))
    if theirs == "edited":
        tp.edit_contact(trid, "Asha Rai", updated="2098-01-01T00:00:00Z")
        tt.edit_task(ttl, ttid, updated="2098-01-01T00:00:00Z", title="Oat milk")
    elif theirs == "deleted":
        tp.remove_contact(trid)
        tt.task_store[ttl].clear()
    people.edit_contact(rid, "A. Rai", updated="2097-01-01T00:00:00Z")
    tasks.edit_task(tl, tid, updated="2097-01-01T00:00:00Z", title="Milk, 2 litres")
    run()
    names = [c["names"][0]["givenName"] for c in tp.contacts.values()]
    assert (names, [t["title"] for t in tt.task_store[ttl]]) == {
        "edited": (["Asha Rai"], ["Oat milk"]), "deleted": ([], []),
        "untouched": (["A. Rai"], ["Milk, 2 litres"])}[theirs]


def test_a_new_file_never_lands_in_a_binned_folder(auth, db, run):
    src, tgt = auth.source_drive(SRC_USER), auth.target_drive(TGT_USER)
    folder = src.add_folder("Reports")
    src.add_binary("one.pdf", data=b"1", parent=folder)
    run(delta=False)
    _signs_in(auth)
    binned = db.get_target_id(SRC_USER, folder, "folder")
    tgt.trash(binned)
    new = src.add_binary("two.pdf", data=b"2", parent=folder)
    run(); run()                                              # the second catch-up must not move it in either
    assert tgt.store[db.get_target_id(SRC_USER, new, "file")]["parents"] == [tgt.root_id]
    assert tgt.store[db.get_target_id(SRC_USER, folder, "folder")]["trashed"]


@pytest.mark.parametrize("used", [False, True])
def test_access_they_removed_is_not_given_back_and_a_new_share_still_comes(auth, db, run, used):
    src, tgt = auth.source_drive(SRC_USER), auth.target_drive(TGT_USER)
    fid = src.add_binary("plan.pdf", data=b"first")
    src.add_permission(fid, "user", "reader", email="client@x.com")
    run(delta=False)
    tid = db.get_target_id(SRC_USER, fid, "file")
    who = lambda: {p.get("emailAddress") for p in tgt.perms[tid] if p["role"] != "owner"}      # noqa: E731
    assert who() == {"client@x.com"}
    if used:
        _signs_in(auth)
    tgt.remove_permission(tid, "client@x.com")
    src.add_permission(fid, "user", "reader", email="partner@x.com")
    run()
    assert who() == ({"partner@x.com"} if used else {"client@x.com", "partner@x.com"})


@pytest.mark.parametrize("used", [False, True])
def test_a_calendar_and_calendar_access_they_removed_stay_removed(auth, db, run, used):
    src, tgt = auth.source_calendar(SRC_USER), auth.target_calendar(TGT_USER)
    team, old = src.add_calendar("Team"), src.add_calendar("Old")
    for cal in ("primary", team):
        src.acls[cal].append({"id": "r1", "role": "reader", "scope": {"type": "user", "value": "client@x.com"}})
    run(delta=False)
    tteam, told = (db.get_target_id(SRC_USER, c, "calendar") for c in (team, old))
    assert tgt.acls["primary"] and tgt.acls[tteam]
    if used:
        _signs_in(auth)
        tgt.calendars().delete(calendarId=told).execute()
    tgt.acls["primary"].clear(); tgt.acls[tteam].clear()
    before = len(tgt.calendar_store)
    read = []
    real = tgt.calendars
    tgt.calendars = lambda: read.append(1) or real()
    run()
    assert [len(tgt.acls["primary"]), len(tgt.acls[tteam])] == ([0, 0] if used else [1, 1])
    assert len(tgt.calendar_store) == before and bool(read) == used      # asked only for an account in use


@pytest.mark.parametrize("admin", [True, False])
def test_the_admins_sign_in_for_setup_is_not_use(auth, db, run, settings, admin):
    """Anybody else's is, however long ago: they stay signed in, and Google notes no later day (lesson 328)."""
    settings.target_admin = TGT_USER if admin else "admin@tenantb.com"
    auth.source_drive(SRC_USER).add_binary("a.pdf", data=b"a")
    run(delta=False)
    _signs_in(auth, "1970-01-01T00:00:00.000Z")
    assert not account_in_use.in_use(auth, db, SRC_USER, TGT_USER)
    _signs_in(auth, "2001-01-01T00:00:00.000Z")
    assert account_in_use.in_use(auth, db, SRC_USER, TGT_USER) is not admin
    _signs_in(auth)
    assert account_in_use.in_use(auth, db, SRC_USER, TGT_USER)


def test_an_automatic_repair_leaves_their_changes_and_an_operators_request_does_not(auth, db, run, settings, monkeypatch):
    auth.source_drive(SRC_USER).add_binary("a.pdf", data=b"a")
    run(delta=False)
    _signs_in(auth)
    R.enable(db)
    seen = []
    monkeypatch.setattr(R, "reconcile_target_copies", lambda *a: 0)
    monkeypatch.setattr(R, "scoped_repair", lambda a, d, st, u, per, p: seen.append((per["gmail"], account_in_use.keeps(st))) or {})
    read = {"item": "m1", "diffs": ["unread state differs"]}
    owed = {"id": "m2", "status": "UNMAPPED_SOURCE"}
    per = {"gmail": {**blank(), "verdict": "DIFFERENCES", "differences": [read], "notCopied": [owed]}}
    R.finished_user(auth, db, settings, SRC_USER, per, None, lambda f: f, lambda m: None)
    assert seen[0][0]["differences"] == [] and seen[0][0]["notCopied"] == [owed] and seen[0][1]
    summary = json.loads(db.conn.execute("SELECT summary FROM verification_repairs").fetchone()[0])
    assert summary["leftToPerson"] and "their own change" in summary["reason"]
    assert R.due_users(db) == []                              # held back once, not checked again every minute
    R.finished_user(auth, db, settings, SRC_USER, per, None, lambda f: f, lambda m: None, requested=True)
    assert seen[1][0]["differences"] == [read] and not seen[1][1]


def test_what_bitport_still_owes_is_told_from_what_they_may_have_changed():
    """Links and a guest's new address are Bitport's own; until lesson 319 nothing of it was put right once somebody had
    signed in, and the new administrator nearly always has."""
    link, guest = f"description: {OLD_LINK}", f"attendees: ['a'] -> ['b'] ({account_in_use.GUEST_SINCE})"
    inside = f"{OLD_LINKS_INSIDE}2 rewrite(s) due)"
    found = {"link": [link], "both": [link, guest], "moved by them": ["start: 10 -> 11", link, guest], "theirs": ["summary: 'x' -> 'y'"],
             "Doc": [inside, "modified time not preserved: 1 -> 2"]}
    left = account_in_use.only_never_arrived({"any": {"missing": [1], "duplicates": [1], "differences": [
        *({"item": k, "diffs": d} for k, d in found.items()), {"item": "file", "scope": "drive-comments", "diffs": ["comment replies differ"]}]}})
    assert {i["item"]: i["diffs"] for i in left["any"]["differences"]} == {
        "link": [link], "both": [link, guest], "moved by them": [link], "Doc": [inside], "file": ["comment replies differ"]}
    assert left["any"]["missing"] == left["any"]["duplicates"] == []


@pytest.mark.parametrize("theirs", [False, True])
def test_a_guest_who_gets_an_account_later_is_let_into_a_meeting_of_somebody_at_work(auth, db, settings, identity, theirs):
    """Their own answer and reminders stay. A series in which they changed a day is left alone: an import would cancel it."""
    settings.source_read_only = True
    src, tgt = auth.source_calendar(SRC_USER), auth.target_calendar(TGT_USER)
    eid = src.add_event("Weekly", ical="weekly@google.com", organizer=SRC_USER, recurrence=["RRULE:FREQ=WEEKLY"], attendees=[
        {"email": SRC_USER, "responseStatus": "accepted"}, {"email": "ben@tenanta.com", "responseStatus": "needsAction"}])
    CalendarMigrator(auth, db, settings, SRC_USER, TGT_USER).run()
    [copy] = tgt.store.values()
    copy["attendees"][0]["responseStatus"], copy["reminders"] = "declined", {"useDefault": False, "overrides": [{"method": "popup", "minutes": 5}]}
    if theirs:
        tgt.add_event("Weekly, later that day", ical="weekly@google.com", organizer=TGT_USER, recurring_event_id=copy["id"])
    bulk_seed_identities(db, [("ben@tenanta.com", "ben@tenantb.com")])
    said = lambda: V.compare_event(src.store[eid], tgt.store[copy["id"]], lambda who: db.resolve_identity(who) or who)      # noqa: E731
    assert account_in_use.GUEST_SINCE in said()[0]
    found = account_in_use.only_never_arrived({"calendar": {"differences": [{"source": eid, "target": copy["id"], "diffs": said()}]}})
    got = finding_repairs.repair_calendar(auth, db, account_in_use.careful(settings), SRC_USER, found["calendar"], apply=True)
    now = tgt.store[copy["id"]]
    assert not got["errors"] and bool(said()) is theirs and got["changed"] == (not theirs)
    assert [(a["email"], a["responseStatus"]) for a in now["attendees"]] == [
        (TGT_USER, "declined"), ("ben@tenanta.com" if theirs else "ben@tenantb.com", "needsAction")]
    assert now["reminders"]["overrides"][0]["minutes"] == 5 and len([e for e in tgt.store.values() if e["status"] != "cancelled"]) == 1 + theirs
