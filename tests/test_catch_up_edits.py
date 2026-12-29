"""What a person changes in the old Workspace after their data was migrated, and the next catch-up must bring:
an edited draft, a meeting's guests and answers (lessons 199, 200). And a dry run, which must bring nothing (201)."""
import base64
import re

import retry_failed
from calendar_engine import CalendarMigrator
from contacts_engine import ContactsMigrator
from db import bulk_seed_identities
from gmail_engine import GmailMigrator
from tasks_engine import TasksMigrator
from tests.conftest import SRC_USER, TGT_USER

COLLEAGUE, NEW_ADDRESS = "bob@tenanta.com", "bob@tenantb.com"
ONE, TWO = b"Subject: offer\r\n\r\nfirst text", b"Subject: offer\r\n\r\nsecond text"


def _mail(auth, db, settings, delta=True):
    m = GmailMigrator(auth, db, settings, SRC_USER, TGT_USER)
    m.run(delta=delta, drive_in_scope=False)
    return m.stats


def _drafts(auth, db, did):
    """The source's draft, its copy, and the copy's own id."""
    tid = db.get_target_id(SRC_USER, did, "draft")
    return auth.source_gmail(SRC_USER).drafts[did]["message"], auth.target_gmail(TGT_USER).drafts[tid]["message"], tid


def test_an_edited_draft_reaches_its_copy_once(auth, db, settings, identity):
    src = auth.source_gmail(SRC_USER)
    did = src.add_draft(ONE)
    _mail(auth, db, settings, delta=False)
    tid = _drafts(auth, db, did)[2]
    src.edit_draft(did, TWO)
    assert _mail(auth, db, settings)["drafts_updated"] == 1
    theirs, copy, same = _drafts(auth, db, did)
    assert copy["raw"] == theirs["raw"] and same == tid and len(auth.target_gmail(TGT_USER).drafts) == 1
    assert _mail(auth, db, settings)["drafts_updated"] == 0


def test_a_draft_changed_in_the_new_account_is_left_to_its_person(auth, db, settings, identity):
    src = auth.source_gmail(SRC_USER)
    did = src.add_draft(ONE)
    _mail(auth, db, settings, delta=False)
    src.edit_draft(did, TWO)
    mine = b"Subject: offer\r\n\r\nmy own words"
    auth.target_gmail(TGT_USER).edit_draft(_drafts(auth, db, did)[2], mine)
    stats = _mail(auth, db, settings)
    assert (stats["drafts_updated"], stats["drafts_skipped"]) == (0, 1)
    assert "my own words" in base64.urlsafe_b64decode(_drafts(auth, db, did)[1]["raw"]).decode()


def test_a_copy_older_than_the_record_is_judged_by_when_each_side_was_saved(auth, db, settings, identity):
    """Drafts migrated before Bitport kept their versions: only one saved after its copy was made is written again."""
    src, tgt = auth.source_gmail(SRC_USER), auth.target_gmail(TGT_USER)
    old, edited, both = (src.add_draft(ONE) for _ in range(3))
    _mail(auth, db, settings, delta=False)
    with db.write() as c:
        c.execute("DELETE FROM mirror_fingerprint")
    made = db.mapped_at(SRC_USER, old, "draft")
    assert made > 1.7e9 and db.mapped_at(SRC_USER, "nothing", "draft") == 0
    for did in (edited, both):
        src.edit_draft(did, TWO)
    for did, there, here in ((old, -86400, 0), (edited, 600, 0), (both, 600, 900)):
        a, b, _ = _drafts(auth, db, did)
        a["internalDate"], b["internalDate"] = str(int(made + there) * 1000), str(int(made + here) * 1000)
    assert _mail(auth, db, settings)["drafts_updated"] == 1
    assert _drafts(auth, db, edited)[1]["raw"] == src.drafts[edited]["message"]["raw"]
    assert _drafts(auth, db, both)[1]["raw"] == src.drafts[old]["message"]["raw"]
    tgt.reset_calls()
    src.reset_calls()
    _mail(auth, db, settings)
    assert [c for c in src.calls_to("drafts.get") if c["id"] != both] == []      # settled: nothing is read again


def _calendar(auth, db, settings, catch_up=False):
    m = CalendarMigrator(auth, db, settings, SRC_USER, TGT_USER)
    m.run(catch_up, "2029-12-01T00:00:00Z" if catch_up else None)      # a catch-up lists only what changed since
    return m.stats


def _meeting(auth, db):
    """A weekly meeting with one guest, one day of it moved, copied; the copy has its own Meet link."""
    bulk_seed_identities(db, [(COLLEAGUE, NEW_ADDRESS)])
    src = auth.source_calendar(SRC_USER)
    series = src.add_event("Weekly", ical="w@tenanta.com", recurrence=["RRULE:FREQ=WEEKLY"],
                           attendees=[{"email": COLLEAGUE, "responseStatus": "needsAction"}])
    day = src.add_event("Weekly (moved)", ical="w@tenanta.com", recurring_event_id=series,
                        event_id=f"{series}_20240610T090000Z", original_start="2024-06-10T09:00:00Z")
    return src, series, day


def test_a_changed_guest_list_reaches_the_copy_and_costs_it_nothing(auth, db, settings, identity):
    src, series, day = _meeting(auth, db)
    _calendar(auth, db, settings)
    tgt = auth.target_calendar(TGT_USER)
    tid, tday = (db.get_target_id(SRC_USER, f"primary::{e}", "event") for e in (series, day))
    tgt.store[tid]["conferenceData"] = {"conferenceId": "new-link"}
    tgt.store[tid]["attendees"][0]["responseStatus"] = "accepted"      # answered in the new account only
    src.edit_event(series, attendees=[{"email": COLLEAGUE, "responseStatus": "needsAction"},
                                      {"email": "customer@partner.com", "responseStatus": "declined"}])
    tgt.reset_calls()
    _calendar(auth, db, settings, catch_up=True)
    copy = tgt.store[tid]
    assert {a["email"]: a["responseStatus"] for a in copy["attendees"]} == {
        NEW_ADDRESS: "accepted", "customer@partner.com": "declined"}
    assert copy["conferenceData"] == {"conferenceId": "new-link"}
    assert tgt.store[tday]["status"] == "confirmed" and tgt.store[tday]["summary"] == "Weekly (moved)"
    assert tgt.call_count("events.import") == 1 and tgt.call_count("events.insert") == 0      # an import tells nobody
    assert not any("attendees" in c["body"] for c in tgt.calls_to("events.patch"))
    tgt.reset_calls()
    _calendar(auth, db, settings)
    assert tgt.call_count("events.import") == tgt.call_count("events.patch") == 0


def test_a_day_that_could_not_be_put_back_is_owed_and_retried(auth, db, settings, identity):
    src, series, day = _meeting(auth, db)
    settings.max_retries = 1
    _calendar(auth, db, settings)
    tgt = auth.target_calendar(TGT_USER)
    src.edit_event(series, attendees=[])
    src.fail_next("events.get", status=404, reason="notFound")
    assert _calendar(auth, db, settings, catch_up=True)["failed"] == 1
    tday = db.get_target_id(SRC_USER, f"primary::{day}", "event")
    assert tgt.store[tday]["status"] == "cancelled" and db.get_audit(SRC_USER, day, "event")["status"] == "FAILED"
    retry_failed.retry(auth, db, settings, apply=True, users={SRC_USER}, item_types=("event",))
    assert tgt.store[tday]["status"] == "confirmed" and db.get_audit(SRC_USER, day, "event")["status"] == "SUCCESS"


def test_an_edit_that_leaves_the_guests_alone_is_patched(auth, db, settings, identity):
    src, series, _ = _meeting(auth, db)
    _calendar(auth, db, settings)
    tgt = auth.target_calendar(TGT_USER)
    tgt.reset_calls()
    src.edit_event(series, summary="Weekly review")
    _calendar(auth, db, settings, catch_up=True)
    assert tgt.call_count("events.import") == 0
    assert tgt.store[db.get_target_id(SRC_USER, f"primary::{series}", "event")]["summary"] == "Weekly review"


def test_a_failed_event_on_another_of_the_persons_calendars_is_retried(auth, db, settings, identity):
    src = auth.source_calendar(SRC_USER)
    cal = src.add_calendar("Team")
    eid = src.add_event_to(cal, "Offsite", ical="o@tenanta.com")
    tgt = auth.target_calendar(TGT_USER)
    tgt.fail_next("events.import", status=403, reason="forbidden")
    _calendar(auth, db, settings)
    assert db.get_audit(SRC_USER, eid, "event")["status"] == "FAILED"
    out = retry_failed.retry(auth, db, settings, apply=True, users={SRC_USER}, item_types=("event",))
    assert out["retried"] == 1 and db.get_audit(SRC_USER, eid, "event")["status"] == "SUCCESS"
    assert [e["summary"] for e in tgt.cal_events[db.get_target_id(SRC_USER, cal, "calendar")].values()] == ["Offsite"]


READS = re.compile(r"\.(get|list|instances|getProfile|batchGet|search)$")


def test_a_dry_run_writes_nothing_to_people_already_migrated(auth, db, settings, identity):
    """It edited events, labels, contacts and tasks that already had a copy: only what was new was held back."""
    g, c = auth.source_gmail(SRC_USER), auth.source_calendar(SRC_USER)
    p, t = auth.source_people(SRC_USER), auth.source_tasks(SRC_USER)
    m, did = g.add_message(b"Message-ID: <m@t>\r\nSubject: s\r\n\r\nbody", ["INBOX"]), g.add_draft(ONE)
    plan = c.add_event("Plan", ical="p@tenanta.com")
    series = c.add_event("Weekly", ical="w@tenanta.com", recurrence=["RRULE:FREQ=WEEKLY"])
    ann, todo = p.add_contact("Ann", email="ann@partner.com"), t.add_list("Todo")
    milk = t.add_task(todo, "Milk")
    p.edit_contact(ann, "Ann", updated="2029-01-01T00:00:00Z")
    t.edit_task(todo, milk, updated="2029-01-01T00:00:00Z")

    def everything(delta):
        out = _mail(auth, db, settings, delta)
        for cls in (CalendarMigrator, ContactsMigrator, TasksMigrator):
            mover = cls(auth, db, settings, SRC_USER, TGT_USER)
            mover.run()
            out[cls.__name__] = mover.stats["updated"]
        return out
    everything(False)
    g.edit_draft(did, TWO)
    g.relabel(m, add=("STARRED",))
    c.edit_event(plan, summary="Plan B", attendees=[{"email": "x@partner.com"}])
    c.add_event("Weekly (moved)", ical="w@tenanta.com", recurring_event_id=series, original_start="2024-06-10T09:00:00Z")
    p.edit_contact(ann, "Anne")
    t.edit_task(todo, milk, title="Oat milk")
    new_side = [auth.target_gmail(TGT_USER), auth.target_calendar(TGT_USER), auth.target_people(TGT_USER),
                auth.target_tasks(TGT_USER)]
    for service in new_side:
        service.reset_calls()
    settings.dry_run = True
    would = everything(True)
    assert [n for service in new_side for n, _ in service.calls if not READS.search(n)] == []
    assert (would["drafts_updated"], would["CalendarMigrator"], would["ContactsMigrator"], would["TasksMigrator"]) == (1, 1, 1, 1)
    settings.dry_run = False
    everything(True)
    assert "STARRED" in auth.target_gmail(TGT_USER).messages[db.get_target_id(SRC_USER, m, "message")]["labelIds"]
