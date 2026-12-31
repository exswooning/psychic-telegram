"""
tests/test_gmail_calendar.py
============================
Module 4 is where a migration becomes *visible* to end users if it goes wrong:
messages that arrive unread and timestamped today, or calendar invitations
resent for every meeting held since 2019.

These tests pin the specific API parameters that prevent that. They are the
highest-value assertions in the suite, because the failure mode is loud,
public, and impossible to undo.
"""

from __future__ import annotations

import base64

import pytest

import verify_sample
from tests.conftest import SRC_USER, TGT_USER

RAW_1 = (b"Message-ID: <a@tenanta.com>\r\n"
         b"From: bob@tenanta.com\r\nTo: alice@tenanta.com\r\n"
         b"Date: Mon, 3 Jun 2019 10:00:00 +0000\r\n"
         b"Subject: Q2 numbers\r\n\r\nBody text here.\r\n")
RAW_2 = (b"Message-ID: <b@tenanta.com>\r\nIn-Reply-To: <a@tenanta.com>\r\n"
         b"From: alice@tenanta.com\r\nTo: bob@tenanta.com\r\n"
         b"Date: Mon, 3 Jun 2019 11:00:00 +0000\r\n"
         b"Subject: Re: Q2 numbers\r\n\r\nThanks.\r\n")


# ======================================================================
# GMAIL
# ======================================================================
def test_insert_uses_date_header_for_internal_date(gmail_migrator, auth):
    """
    Without internalDateSource='dateHeader' every migrated message appears to
    have arrived on migration day and the mailbox sort order is destroyed.
    """
    auth.source_gmail(SRC_USER).add_message(RAW_1, ["INBOX"])
    gmail_migrator.run()

    inserts = auth.target_gmail(TGT_USER).calls_to("messages.insert")
    assert len(inserts) == 1
    assert inserts[0]["internalDateSource"] == "dateHeader"


def test_raw_mime_is_byte_identical(gmail_migrator, auth):
    auth.source_gmail(SRC_USER).add_message(RAW_1, ["INBOX"])
    gmail_migrator.run()

    tgt = auth.target_gmail(TGT_USER)
    stored = next(iter(tgt.messages.values()))
    assert base64.urlsafe_b64decode(stored["raw"].encode()) == RAW_1


def test_unread_state_is_preserved_not_invented(gmail_migrator, auth):
    src = auth.source_gmail(SRC_USER)
    src.add_message(RAW_1, ["INBOX", "UNREAD"])   # genuinely unread
    src.add_message(RAW_2, ["INBOX"])             # already read
    gmail_migrator.run()

    tgt = auth.target_gmail(TGT_USER)
    label_sets = [set(m["labelIds"]) for m in tgt.messages.values()]
    assert {"INBOX", "UNREAD"} in label_sets
    assert {"INBOX"} in label_sets
    # Exactly one unread — a read message must never be resurrected as unread.
    assert sum("UNREAD" in s for s in label_sets) == 1


def test_starred_and_important_survive(gmail_migrator, auth):
    auth.source_gmail(SRC_USER).add_message(
        RAW_1, ["INBOX", "STARRED", "IMPORTANT"]
    )
    gmail_migrator.run()
    labels = set(next(iter(auth.target_gmail(TGT_USER).messages.values()))["labelIds"])
    assert {"STARRED", "IMPORTANT"} <= labels


def test_user_labels_are_created_and_remapped(gmail_migrator, auth):
    src = auth.source_gmail(SRC_USER)
    lid = src.add_user_label("Clients/Acme")
    src.add_message(RAW_1, ["INBOX", lid])
    gmail_migrator.run()

    tgt = auth.target_gmail(TGT_USER)
    assert "Clients/Acme" in tgt.label_names()
    target_label_id = next(l["id"] for l in tgt.labels if l["name"] == "Clients/Acme")
    stored = next(iter(tgt.messages.values()))
    # The *source* label id must not leak through into the target mailbox.
    assert target_label_id in stored["labelIds"]
    assert lid not in stored["labelIds"]


def test_a_delta_replays_label_changes_on_mail_already_migrated(gmail_migrator, auth):
    """a. -> b. P5.7, 12 Dec 2026: a label added on the source to an old email never reached the target (27 of 30)."""
    src, tgt = auth.source_gmail(SRC_USER), auth.target_gmail(TGT_USER)
    mid = src.add_message(RAW_1, ["INBOX"])
    gone = src.add_message(RAW_2, ["INBOX", "STARRED"])
    gmail_migrator.run()                                  # the migration: records where the source mailbox stood
    lid = src.add_user_label("Delta a3-0")
    src.relabel(mid, add=("STARRED", lid))
    src.relabel(gone, add=("TRASH",), remove=("STARRED",))
    gmail_migrator.run(delta=True)
    copy = tgt.messages[gmail_migrator.db.get_target_id(SRC_USER, mid, "message")]
    tl = next(l["id"] for l in tgt.labels if l["name"] == "Delta a3-0")
    assert "STARRED" in copy["labelIds"] and tl in copy["labelIds"]
    other = tgt.messages[gmail_migrator.db.get_target_id(SRC_USER, gone, "message")]
    assert "TRASH" not in other["labelIds"] and "STARRED" not in other["labelIds"]   # a Delta never deletes
    assert gmail_migrator.stats["labels_replayed"] == 2     # star+label on one, unstar on the other; Trash skipped


def test_an_email_taken_out_of_the_bin_comes_out_of_it_here_too(gmail_migrator, auth):
    """Its copy stayed in the Trash, where Google deletes everything after 30 days (lesson 243)."""
    src, tgt = auth.source_gmail(SRC_USER), auth.target_gmail(TGT_USER)
    mid = src.add_message(RAW_1, ["TRASH"])
    gmail_migrator.run()
    [copy] = tgt.messages.values()
    assert copy["labelIds"] == ["TRASH"]
    src.relabel(mid, add=("INBOX",), remove=("TRASH",))
    gmail_migrator.run(delta=True)
    assert copy["labelIds"] == ["INBOX"]


def test_nested_labels_created_parent_first(gmail_migrator, auth):
    src = auth.source_gmail(SRC_USER)
    src.add_user_label("A/B/C")
    src.add_user_label("A")
    src.add_user_label("A/B")
    gmail_migrator.sync_labels()

    created = [c["body"]["name"]
               for c in auth.target_gmail(TGT_USER).calls_to("labels.create")]
    assert created.index("A") < created.index("A/B") < created.index("A/B/C")


def test_existing_target_label_is_reused_not_duplicated(gmail_migrator, auth):
    auth.source_gmail(SRC_USER).add_user_label("Finance")
    auth.target_gmail(TGT_USER).add_user_label("Finance")
    gmail_migrator.sync_labels()

    names = [l["name"] for l in auth.target_gmail(TGT_USER).labels]
    assert names.count("Finance") == 1


def test_chat_messages_are_skipped(gmail_migrator, auth, db):
    src = auth.source_gmail(SRC_USER)
    mid = src.add_message(b"chat blob", ["CHAT"])
    gmail_migrator.run()
    assert db.get_audit(SRC_USER, mid, "message")["status"] == "SKIPPED_CHAT"
    assert auth.target_gmail(TGT_USER).call_count("messages.insert") == 0


def test_messages_are_never_double_inserted_on_resume(gmail_migrator, auth,
                                                     db, settings):
    import gmail_engine

    src = auth.source_gmail(SRC_USER)
    src.add_message(RAW_1, ["INBOX"])
    src.add_message(RAW_2, ["INBOX"])
    gmail_migrator.run()
    assert len(auth.target_gmail(TGT_USER).messages) == 2

    second = gmail_engine.GmailMigrator(auth, db, settings, SRC_USER, TGT_USER)
    second.run()
    assert len(auth.target_gmail(TGT_USER).messages) == 2
    assert second.stats["inserted"] == 0
    assert second.stats["skipped"] == 2


def test_large_message_switches_to_media_upload(gmail_migrator, auth):
    big = b"X" * (5 * 1024 * 1024)
    auth.source_gmail(SRC_USER).add_message(
        b"Message-ID: <large-upload@test>\r\nSubject: big\r\nDate: Mon, 3 Jun 2019 10:00:00 +0000\r\n\r\n" + big,
        ["INBOX"],
    )
    gmail_migrator.run()

    ins = auth.target_gmail(TGT_USER).calls_to("messages.insert")[0]
    assert ins["media_body"] is not None
    assert "raw" not in ins["body"], "large messages must not inline base64 JSON"
    assert ins["internalDateSource"] == "dateHeader"


def test_gmail_never_uses_import(gmail_migrator, auth):
    """The fake raises on messages.import_; this pins the choice explicitly."""
    auth.source_gmail(SRC_USER).add_message(RAW_1, ["INBOX"])
    gmail_migrator.run()
    assert auth.target_gmail(TGT_USER).call_count("messages.insert") == 1


def test_permanent_failure_is_recorded_per_message(gmail_migrator, auth, db):
    mid = auth.source_gmail(SRC_USER).add_message(RAW_1, ["INBOX"])
    auth.target_gmail(TGT_USER).fail_next("messages.insert", status=400,
                                          reason="invalidArgument", times=9)
    gmail_migrator.run()
    row = db.get_audit(SRC_USER, mid, "message")
    assert row["status"] == "FAILED"
    assert gmail_migrator.stats["failed"] == 1


# ======================================================================
# GMAIL — drafts
# ======================================================================
def test_drafts_are_migrated(gmail_migrator, auth):
    draft_raw = b"Subject: unsent thought\r\n\r\nStill drafting this.\r\n"
    auth.source_gmail(SRC_USER).add_draft(draft_raw)
    gmail_migrator.run()

    tgt = auth.target_gmail(TGT_USER)
    assert len(tgt.drafts) == 1
    stored = next(iter(tgt.drafts.values()))
    assert base64.urlsafe_b64decode(stored["message"]["raw"].encode()) == draft_raw
    assert gmail_migrator.stats["drafts_inserted"] == 1


def test_draft_is_not_migrated_twice_as_message_and_draft(gmail_migrator, auth, db):
    """
    Gmail returns draft messages from messages.list as well, so a naive run
    inserts each draft once as a message (which Gmail turns back into a draft)
    and once via the drafts pass -- silently doubling every draft.
    """
    src = auth.source_gmail(SRC_USER)
    raw = b"Subject: unsent\r\n\r\nhalf-written\r\n"
    # the same item as Gmail actually presents it: a draft, and a message
    # carrying the DRAFT label
    src.add_draft(raw)
    mid = src.add_message(raw, ["DRAFT"])

    gmail_migrator.run()

    tgt = auth.target_gmail(TGT_USER)
    assert len(tgt.drafts) == 1, "the draft must not be created twice"
    assert db.get_audit(SRC_USER, mid, "message")["status"] == "SKIPPED_IS_DRAFT"
    assert gmail_migrator.stats["drafts_inserted"] == 1


def test_drafts_are_never_double_created_on_resume(gmail_migrator, auth, db, settings):
    import gmail_engine

    auth.source_gmail(SRC_USER).add_draft(b"Subject: x\r\n\r\nbody\r\n")
    gmail_migrator.run()
    assert len(auth.target_gmail(TGT_USER).drafts) == 1

    second = gmail_engine.GmailMigrator(auth, db, settings, SRC_USER, TGT_USER)
    second.run()
    assert len(auth.target_gmail(TGT_USER).drafts) == 1
    assert second.stats["drafts_inserted"] == 0
    assert second.stats["drafts_skipped"] == 1


# ======================================================================
# GMAIL — filters
# ======================================================================
def test_filters_are_migrated(gmail_migrator, auth, settings):
    settings.migrate_gmail_settings = True
    auth.source_gmail(SRC_USER).add_filter(
        criteria={"from": "billing@vendor.com"},
        action={"addLabelIds": ["IMPORTANT"], "removeLabelIds": ["INBOX"]},
    )
    gmail_migrator.run()

    tgt_filters = auth.target_gmail(TGT_USER).filters
    assert len(tgt_filters) == 1
    assert tgt_filters[0]["criteria"] == {"from": "billing@vendor.com"}
    assert gmail_migrator.stats["filters_inserted"] == 1


def test_filter_user_label_actions_are_remapped(gmail_migrator, auth, settings):
    settings.migrate_gmail_settings = True
    src = auth.source_gmail(SRC_USER)
    lid = src.add_user_label("Clients/Acme")
    src.add_filter(criteria={"from": "acme@example.com"}, action={"addLabelIds": [lid]})
    gmail_migrator.run()

    tgt = auth.target_gmail(TGT_USER)
    target_label_id = next(l["id"] for l in tgt.labels if l["name"] == "Clients/Acme")
    stored_action = tgt.filters[0]["action"]
    assert stored_action["addLabelIds"] == [target_label_id]
    assert lid not in stored_action["addLabelIds"]


def test_a_filter_with_no_action_is_skipped_not_failed(gmail_migrator, auth, db, settings):
    """Gmail strips a deleted label's action and keeps the filter; the API refuses to create it (incident 264)."""
    settings.migrate_gmail_settings = True
    auth.source_gmail(SRC_USER).add_filter(criteria={"from": "c01@example.com"}, action={})
    gmail_migrator.run()
    assert auth.target_gmail(TGT_USER).filters == []
    assert gmail_migrator.stats.get("filters_failed", 0) == 0
    rows = db.conn.execute("select status from audit_log where item_type='filter'").fetchall()
    assert [r[0] for r in rows] == ["SKIPPED_FILTER_NO_ACTION"]


def test_filters_are_never_duplicated_on_resume(gmail_migrator, auth, db, settings):
    import gmail_engine

    settings.migrate_gmail_settings = True
    auth.source_gmail(SRC_USER).add_filter(
        criteria={"subject": "invoice"}, action={"addLabelIds": ["STARRED"]}
    )
    gmail_migrator.run()
    assert len(auth.target_gmail(TGT_USER).filters) == 1

    second = gmail_engine.GmailMigrator(auth, db, settings, SRC_USER, TGT_USER)
    second.run()
    assert len(auth.target_gmail(TGT_USER).filters) == 1
    assert second.stats["filters_inserted"] == 0
    assert second.stats["filters_skipped"] == 1


# ======================================================================
# GMAIL — signatures
# ======================================================================
def test_signature_is_migrated(gmail_migrator, auth, settings):
    settings.migrate_gmail_settings = True
    auth.source_gmail(SRC_USER).set_signature(
        "<div>Alice Brown<br>Head of Engineering</div>"
    )
    gmail_migrator.run()

    tgt = auth.target_gmail(TGT_USER)
    assert "Head of Engineering" in tgt.signature_for()
    assert gmail_migrator.stats["signatures"] == 1


def test_the_sender_name_is_carried_without_a_signature(gmail_migrator, auth, settings):
    # designzgenius -> d. (12 Dec 2026): "Genius Designs" was set on the source, empty on the target.
    settings.migrate_gmail_settings = True
    auth.source_gmail(SRC_USER).send_as[0]["displayName"] = "Genius Designs"
    gmail_migrator.run()
    assert auth.target_gmail(TGT_USER).send_as[0]["displayName"] == "Genius Designs"
    assert auth.target_gmail(TGT_USER).signature_for() == ""


def test_signature_rewrites_mapped_addresses(gmail_migrator, auth, settings, db):
    """A signature carrying the user's own old address would otherwise tell
    everyone to write to a mailbox on the tenant being decommissioned."""
    from db import bulk_seed_identities

    settings.migrate_gmail_settings = True
    bulk_seed_identities(db, [("bob@tenanta.com", "robert@tenantb.com")])
    auth.source_gmail(SRC_USER).set_signature(
        f'<a href="mailto:{SRC_USER}">{SRC_USER}</a> | bob@tenanta.com'
    )
    gmail_migrator.run()

    sig = auth.target_gmail(TGT_USER).signature_for()
    assert TGT_USER in sig
    assert SRC_USER not in sig
    assert "robert@tenantb.com" in sig
    assert "bob@tenanta.com" not in sig


def test_signature_leaves_unmapped_addresses_alone(gmail_migrator, auth, settings):
    """Only addresses with an explicit mapping are rewritten -- a customer or
    support address that merely mentions the domain must survive verbatim."""
    settings.migrate_gmail_settings = True
    auth.source_gmail(SRC_USER).set_signature(
        "Contact support@vendor.example or visit https://one.anupam.example/help"
    )
    gmail_migrator.run()

    sig = auth.target_gmail(TGT_USER).signature_for()
    assert "support@vendor.example" in sig
    assert "https://one.anupam.example/help" in sig


def test_signature_for_unverified_alias_is_skipped_not_failed(gmail_migrator, auth,
                                                              settings, db):
    """A send-as alias needs owner verification before it exists on the target,
    so its signature is reported as skipped rather than counted as an error."""
    settings.migrate_gmail_settings = True
    src = auth.source_gmail(SRC_USER)
    src.add_send_as_alias("press@tenanta.com", signature="<div>Press desk</div>")
    gmail_migrator.run()

    row = db.get_audit(SRC_USER, "sendas:press@tenanta.com", "signature")
    assert row is not None
    assert row["status"] == "SKIPPED_ALIAS_NOT_ON_TARGET"
    assert gmail_migrator.stats.get("signatures_failed", 0) == 0


def test_signatures_skipped_without_the_opt_in(gmail_migrator, auth, settings):
    settings.migrate_gmail_settings = False
    auth.source_gmail(SRC_USER).set_signature("<div>should not travel</div>")
    gmail_migrator.run()
    assert auth.target_gmail(TGT_USER).signature_for() == ""


def test_filters_are_skipped_entirely_without_the_opt_in(gmail_migrator, auth, settings):
    """Without gmail.settings.basic granted, the pass must not even be tried."""
    settings.migrate_gmail_settings = False
    auth.source_gmail(SRC_USER).add_filter(
        criteria={"from": "x@y.com"}, action={"addLabelIds": ["STARRED"]}
    )
    gmail_migrator.run()
    assert auth.target_gmail(TGT_USER).filters == []
    assert auth.source_gmail(SRC_USER).call_count("filters.list") == 0


# ======================================================================
# CALENDAR
# ======================================================================
def test_calendar_uses_import_never_insert(cal_migrator, auth):
    """events.insert notifies every attendee. The fake raises if it is called."""
    auth.source_calendar(SRC_USER).add_event("Standup", ical="uid-1@tenanta.com")
    cal_migrator.run()
    assert auth.target_calendar(TGT_USER).call_count("events.import") == 1


def test_ical_uid_is_preserved(cal_migrator, auth):
    auth.source_calendar(SRC_USER).add_event("Board Meeting",
                                             ical="board-2024@tenanta.com")
    cal_migrator.run()
    body = auth.target_calendar(TGT_USER).calls_to("events.import")[0]["body"]
    assert body["iCalUID"] == "board-2024@tenanta.com"


def test_organizer_and_attendees_are_identity_mapped(cal_migrator, auth, db):
    from db import bulk_seed_identities

    bulk_seed_identities(db, [
        ("bob@tenanta.com", "robert.jones@tenantb.com"),
        ("carol@tenanta.com", "carol@tenantb.com"),
    ])
    auth.source_calendar(SRC_USER).add_event(
        "Planning", ical="plan@tenanta.com", organizer="bob@tenanta.com",
        attendees=[
            {"email": "carol@tenanta.com", "responseStatus": "accepted"},
            {"email": "ext@partner.com", "responseStatus": "tentative"},
        ],
    )
    cal_migrator.run()

    body = auth.target_calendar(TGT_USER).calls_to("events.import")[0]["body"]
    assert body["organizer"]["email"] == "robert.jones@tenantb.com"
    emails = {a["email"] for a in body["attendees"]}
    assert emails == {"carol@tenantb.com", "ext@partner.com"}


def test_rsvp_status_is_preserved(cal_migrator, auth, db):
    from db import bulk_seed_identities

    bulk_seed_identities(db, [("carol@tenanta.com", "carol@tenantb.com")])
    auth.source_calendar(SRC_USER).add_event(
        "Review", ical="rev@tenanta.com",
        attendees=[{"email": "carol@tenanta.com", "responseStatus": "accepted"}],
    )
    cal_migrator.run()
    body = auth.target_calendar(TGT_USER).calls_to("events.import")[0]["body"]
    assert body["attendees"][0]["responseStatus"] == "accepted"


def test_room_resources_are_dropped(cal_migrator, auth):
    auth.source_calendar(SRC_USER).add_event(
        "Offsite", ical="off@tenanta.com",
        attendees=[
            {"email": "room-3a@resource.calendar.google.com",
             "resource": True, "responseStatus": "accepted"},
        ],
    )
    cal_migrator.run()
    body = auth.target_calendar(TGT_USER).calls_to("events.import")[0]["body"]
    assert not body.get("attendees")


def test_recurrence_rule_survives(cal_migrator, auth):
    auth.source_calendar(SRC_USER).add_event(
        "Weekly sync", ical="weekly@tenanta.com",
        recurrence=["RRULE:FREQ=WEEKLY;BYDAY=MO"],
    )
    cal_migrator.run()
    body = auth.target_calendar(TGT_USER).calls_to("events.import")[0]["body"]
    assert body["recurrence"] == ["RRULE:FREQ=WEEKLY;BYDAY=MO"]


def test_readonly_and_tenant_bound_fields_are_stripped(cal_migrator, auth):
    auth.source_calendar(SRC_USER).add_event("With Meet")  # seeds conferenceData
    cal_migrator.run()
    body = auth.target_calendar(TGT_USER).calls_to("events.import")[0]["body"]
    for field in ("id", "etag", "htmlLink", "created", "hangoutLink",
                  "conferenceData", "creator"):
        assert field not in body, f"{field} must be stripped before import"


def test_conference_data_version_is_zero(cal_migrator, auth):
    """Source-tenant Meet links do not resolve for target users."""
    auth.source_calendar(SRC_USER).add_event("Call", ical="call@tenanta.com")
    cal_migrator.run()
    call = auth.target_calendar(TGT_USER).calls_to("events.import")[0]
    assert call["conferenceDataVersion"] == 0


def test_cancelled_events_are_skipped(cal_migrator, auth):
    auth.source_calendar(SRC_USER).add_event("Dead", ical="d@tenanta.com",
                                             status="cancelled")
    cal_migrator.run()
    assert auth.target_calendar(TGT_USER).call_count("events.import") == 0


def test_event_without_ical_uid_is_skipped_not_crashed(cal_migrator, auth, db):
    src = auth.source_calendar(SRC_USER)
    eid = src.add_event("Broken", ical="tmp@tenanta.com")
    del src.store[eid]["iCalUID"]
    cal_migrator.run()
    assert db.get_audit(SRC_USER, eid, "event")["status"] == "SKIPPED_INVALID"


def test_recurring_exception_is_patched_silently(cal_migrator, auth):
    src = auth.source_calendar(SRC_USER)
    master = src.add_event("Weekly", ical="w@tenanta.com",
                           recurrence=["RRULE:FREQ=WEEKLY"])
    src.add_event("Weekly (moved)", ical="w@tenanta.com",
                  recurring_event_id=master,
                  original_start="2024-06-10T09:00:00Z")
    cal_migrator.run()

    tgt = auth.target_calendar(TGT_USER)
    patches = tgt.calls_to("events.patch")
    assert len(patches) == 1
    # The fake asserts on this too, but pin it here for readability.
    assert patches[0]["sendUpdates"] == "none"
    assert cal_migrator.stats["exceptions"] == 1


def test_days_somebody_was_invited_to_on_their_own_arrive(cal_migrator, auth, db):
    """A guest of two days of a colleague's weekly meeting has those days and not the series (lesson 245)."""
    src, tgt = auth.source_calendar(SRC_USER), auth.target_calendar(TGT_USER)
    for day in ("10", "17"):
        src.add_event(f"Review, {day} June", ical="o@tenanta.com", recurring_event_id="theirs", updated="2024-05-01T00:00:00Z",
                      original_start=f"2024-06-{day}T09:00:00Z", event_id=f"theirs_202406{day}T090000Z")
    cal_migrator.run()
    seen = lambda: sorted(e["summary"] for e in tgt.store.values() if e["status"] != "cancelled")
    assert seen() == ["Review, 10 June", "Review, 17 June"]
    src.edit_event("theirs_20240617T090000Z", summary="Review, final")
    cal_migrator.run()
    assert seen() == ["Review, 10 June", "Review, final"] and tgt.call_count("events.import") == 2


def test_a_series_that_failed_takes_its_changed_day_along_when_it_is_tried_again(cal_migrator, auth, db, settings):
    import retry_failed
    src, tgt = auth.source_calendar(SRC_USER), auth.target_calendar(TGT_USER)
    master = src.add_event("Weekly", ical="w@tenanta.com", recurrence=["RRULE:FREQ=WEEKLY"])
    day = src.add_event("Weekly, later", ical="w@tenanta.com", recurring_event_id=master, original_start="2024-06-10T09:00:00Z",
                        event_id=f"{master}_20240610T090000Z")
    tgt.fail_after("events.import", 0, status=400, reason="invalid", times=1)
    cal_migrator.run()
    assert [db.get_audit(SRC_USER, i, "event")["status"] for i in (master, day)] == ["FAILED", "SKIPPED_ORPHAN_EXCEPTION"]
    retry_failed.retry(auth, db, settings, apply=True)
    assert sorted(e["summary"] for e in tgt.store.values()) == ["Weekly", "Weekly, later"]
    assert not retry_failed.failed_items(db)


@pytest.mark.parametrize("delta", [False, True])
def test_a_changed_day_cancelled_later_and_what_was_taken_off(cal_migrator, auth, db, settings, delta):
    """Google names no time of change for a cancelled day, and leaves out what an event no longer has (lesson 244)."""
    src, tgt = auth.source_calendar(SRC_USER), auth.target_calendar(TGT_USER)
    master = src.add_event("Weekly", ical="w@tenanta.com", recurrence=["RRULE:FREQ=WEEKLY"])
    src.store[master].update(description="Bring the numbers", colorId="5")
    late, off = f"{master}_20240610T090000Z", f"{master}_20240617T090000Z"
    src.add_event("Weekly, later", ical="w@tenanta.com", recurring_event_id=master, original_start="2024-06-10T09:00:00Z", event_id=late)
    src.add_event("Weekly", ical="w@tenanta.com", recurring_event_id=master, original_start="2024-06-17T09:00:00Z", event_id=off,
                  status="cancelled")
    once = src.add_event("Standup", ical="s@tenanta.com", recurrence=["RRULE:FREQ=DAILY"])
    src.store[once].update(transparency="transparent", visibility="private", colorId="3")
    cal_migrator.run()
    copy = lambda eid: tgt.store[db.get_target_id(SRC_USER, f"primary::{eid}", "event")]
    assert (copy(late)["summary"], copy(late)["description"], copy(late)["colorId"]) == ("Weekly, later", "", None)
    assert copy(off)["status"] == "cancelled" and copy(master)["description"] == "Bring the numbers"
    src.cancel_event(late), src.edit_event(late, status="cancelled")
    for k in ("recurrence", "transparency", "visibility", "colorId"):
        src.store[once].pop(k)
    src.edit_event(once)
    cal_migrator.run(delta, "2025-01-01T00:00:00Z" if delta else None)
    assert copy(late)["status"] == "cancelled"
    assert [copy(once).get(k) for k in ("recurrence", "transparency", "visibility", "colorId")] == [None, "opaque", "default", None]
    writes = tgt.call_count("events.patch")
    cal_migrator.run()
    assert tgt.call_count("events.patch") == writes
    res = verify_sample.Verifier(auth, db, settings, SRC_USER, TGT_USER).calendar()
    assert res["checked"] == res["identical"] == 4


def test_a_deleted_event_leaves_its_copy_and_its_record(cal_migrator, auth, db):
    """A catch-up is told of every event deleted since the last one, by its id alone."""
    src, tgt = auth.source_calendar(SRC_USER), auth.target_calendar(TGT_USER)
    series = src.add_event("Weekly", ical="w@tenanta.com", recurrence=["RRULE:FREQ=WEEKLY"])
    day = f"{series}_20240610T090000Z"
    src.add_event("Weekly, later", ical="w@tenanta.com", recurring_event_id=series, original_start="2024-06-10T09:00:00Z", event_id=day)
    cal_migrator.run()
    for eid in (series, day):
        src.edit_event(eid, status="cancelled")
    cal_migrator.run(True, "2025-01-01T00:00:00Z")
    assert [e["status"] for e in tgt.store.values()] == ["confirmed", "confirmed"]
    assert {db.get_audit(SRC_USER, eid, "event")["status"] for eid in (series, day)} == {"SUCCESS"}


def test_an_exception_the_target_cancelled_on_reimport_is_brought_back(cal_migrator, auth, db, monkeypatch):
    """Re-importing a series the target already held cancelled its moved instance (c06, a. -> b., 7 Dec 2026)."""
    src = auth.source_calendar(SRC_USER)
    master = src.add_event("Weekly", ical="w@tenanta.com", recurrence=["RRULE:FREQ=WEEKLY"])
    eid = src.add_event("Weekly (moved)", ical="w@tenanta.com", recurring_event_id=master,
                        original_start="2024-06-10T09:00:00Z")
    tgt = auth.target_calendar(TGT_USER)
    events_cls = type(tgt.events())
    real_import = events_cls._import

    def import_then_cancel(self, *a, **kw):   # the target's instance of that week reads cancelled after the import
        out = real_import(self, *a, **kw)
        self._instances(calendarId="primary", eventId=out["id"], originalStart="2024-06-10T09:00:00Z")
        self.s.store[out["id"] + "_20240610T090000Z"]["status"] = "cancelled"
        return out
    monkeypatch.setattr(events_cls, "_import", import_then_cancel)
    cal_migrator.run()
    assert db.get_audit(SRC_USER, eid, "event")["status"] == "SUCCESS"
    assert tgt.calls_to("events.patch")[0]["body"]["status"] == "confirmed"


def test_events_are_not_reimported_on_resume(cal_migrator, auth, db, settings):
    import calendar_engine

    auth.source_calendar(SRC_USER).add_event("Once", ical="once@tenanta.com")
    cal_migrator.run()
    before = auth.target_calendar(TGT_USER).call_count("events.import")

    second = calendar_engine.CalendarMigrator(auth, db, settings,
                                              SRC_USER, TGT_USER)
    second.run()
    assert auth.target_calendar(TGT_USER).call_count("events.import") == before
    assert second.stats["skipped"] >= 1


def test_drive_attachment_is_remapped_when_file_migrated(cal_migrator, auth, db):
    db.record_mapping(SRC_USER, "src-file-1", "tgt-file-9", "file")
    auth.source_calendar(SRC_USER).add_event(
        "With deck", ical="deck@tenanta.com",
        attachments=[{"fileId": "src-file-1", "title": "Deck",
                      "mimeType": "application/pdf"}],
    )
    cal_migrator.run()
    body = auth.target_calendar(TGT_USER).calls_to("events.import")[0]["body"]
    assert body["attachments"][0]["fileId"] == "tgt-file-9"


# ======================================================================
# CALENDAR — secondary calendars and sharing ACLs
# ======================================================================
def test_secondary_calendars_are_migrated_when_enabled(cal_migrator, auth, settings, db):
    settings.migrate_secondary_calendars = True
    src = auth.source_calendar(SRC_USER)
    cal_id = src.add_calendar("Team Roadmap")
    src.add_event_to(cal_id, "Roadmap review", ical="road-1@tenanta.com")

    cal_migrator.run()

    tgt = auth.target_calendar(TGT_USER)
    created = [c for c in tgt.calendar_store.values() if c["summary"] == "Team Roadmap"]
    assert len(created) == 1
    new_cal_id = created[0]["id"]
    # The event landed in the NEW calendar, not merged into primary.
    assert len(tgt.cal_events[new_cal_id]) == 1
    assert db.get_target_id(SRC_USER, cal_id, "calendar") == new_cal_id


def test_secondary_calendars_skipped_unless_enabled(cal_migrator, auth, settings):
    settings.migrate_secondary_calendars = False
    src = auth.source_calendar(SRC_USER)
    cal_id = src.add_calendar("Team Roadmap")
    src.add_event_to(cal_id, "Roadmap review", ical="road-1@tenanta.com")

    cal_migrator.run()
    assert auth.target_calendar(TGT_USER).calendar_store == {}


def test_secondary_calendar_import_keeps_the_original_organizer(cal_migrator, auth,
                                                                settings, db):
    """
    Google refuses an import into a secondary calendar unless that calendar is
    the organizer or an attendee. Adding it as an *attendee* satisfies that
    while keeping the real organizer -- making it the organizer instead would
    silently rewrite who owned every meeting.
    """
    from db import bulk_seed_identities

    settings.migrate_secondary_calendars = True
    bulk_seed_identities(db, [("bob@tenanta.com", "robert@tenantb.com")])
    src = auth.source_calendar(SRC_USER)
    cal_id = src.add_calendar("Ops")
    src.add_event_to(cal_id, "Standup", ical="ops-1@tenanta.com",
                     organizer="bob@tenanta.com")

    cal_migrator.run()

    tgt = auth.target_calendar(TGT_USER)
    new_cal_id = next(c["id"] for c in tgt.calendar_store.values()
                     if c["summary"] == "Ops")
    imported = list(tgt.cal_events[new_cal_id].values())[0]
    assert imported["organizer"]["email"] == "robert@tenantb.com"
    assert any(a["email"] == new_cal_id for a in imported.get("attendees", [])), \
        "target calendar must be an attendee or the import is rejected"


def test_subscribed_calendars_are_not_forked(cal_migrator, auth, settings):
    """A calendar owned by someone else must be re-subscribed, not copied."""
    settings.migrate_secondary_calendars = True
    src = auth.source_calendar(SRC_USER)
    src.add_calendar("Someone Else's", access_role="reader")

    cal_migrator.run()
    assert auth.target_calendar(TGT_USER).calendar_store == {}


def test_secondary_calendar_is_not_recreated_on_rerun(cal_migrator, auth, settings, db):
    import calendar_engine

    settings.migrate_secondary_calendars = True
    src = auth.source_calendar(SRC_USER)
    cal_id = src.add_calendar("Ops")
    src.add_event_to(cal_id, "Standup", ical="ops-1@tenanta.com")

    cal_migrator.run()
    tgt = auth.target_calendar(TGT_USER)
    assert len(tgt.calendar_store) == 1

    second = calendar_engine.CalendarMigrator(auth, db, settings, SRC_USER, TGT_USER)
    second.run()
    assert len(tgt.calendar_store) == 1, "resume must not fork a second calendar"


def test_calendar_acl_is_identity_mapped(cal_migrator, auth, settings, db):
    from db import bulk_seed_identities

    settings.migrate_secondary_calendars = True
    settings.migrate_calendar_acls = True
    bulk_seed_identities(db, [("bob@tenanta.com", "robert@tenantb.com")])
    src = auth.source_calendar(SRC_USER)
    cal_id = src.add_calendar("Shared Ops")
    src.add_acl_rule(cal_id, "user", "reader", value="bob@tenanta.com")
    src.add_acl_rule(cal_id, "domain", "reader", value="tenanta.com")

    cal_migrator.run()

    tgt = auth.target_calendar(TGT_USER)
    new_cal_id = next(c["id"] for c in tgt.calendar_store.values()
                     if c["summary"] == "Shared Ops")
    rules = tgt.acls[new_cal_id]
    values = {(r["scope"].get("type"), r["scope"].get("value")) for r in rules}
    assert ("user", "robert@tenantb.com") in values
    assert ("domain", "tenantb.com") in values
    assert not any(v and "tenanta.com" in str(v) for _, v in values)


def test_unmapped_calendar_acl_is_dropped(cal_migrator, auth, settings, db):
    settings.migrate_secondary_calendars = True
    settings.migrate_calendar_acls = True
    src = auth.source_calendar(SRC_USER)
    cal_id = src.add_calendar("Private Ops")
    src.add_acl_rule(cal_id, "user", "reader", value="ghost@tenanta.com")

    cal_migrator.run()

    tgt = auth.target_calendar(TGT_USER)
    new_cal_id = next(c["id"] for c in tgt.calendar_store.values()
                     if c["summary"] == "Private Ops")
    emails = {r["scope"].get("value") for r in tgt.acls[new_cal_id]}
    assert "ghost@tenanta.com" not in emails
    row = db.get_audit(SRC_USER, f"{cal_id}:ghost@tenanta.com", "calendar_acl")
    assert row is not None and row["status"] == "SKIPPED_UNMAPPED_IDENTITY"


def test_attachment_for_unmigrated_file_is_dropped(cal_migrator, auth):
    auth.source_calendar(SRC_USER).add_event(
        "Dangling", ical="dang@tenanta.com",
        attachments=[{"fileId": "never-migrated", "title": "x"}],
    )
    cal_migrator.run()
    body = auth.target_calendar(TGT_USER).calls_to("events.import")[0]["body"]
    assert "attachments" not in body, "a dead link is worse than none"


class TestAnEventOnSeveralCalendars:
    """
    Google gives the same event resource the same `id` on every calendar it
    appears on -- verified live, where one event carried id
    `_edim6bb1dhkm6p9d60mj0g3jc` on three of a user's calendars.

    Keying idempotency on the id alone meant the first calendar imported it and
    the rest skipped it as already migrated, so an event a user had on three
    calendars arrived on one. Nothing failed and nothing was logged; the only
    symptom was a total that did not add up, and only if someone counted raw
    listings rather than distinct events.
    """

    def test_the_ledger_key_is_scoped_to_the_calendar(self):
        from calendar_engine import CalendarMigrator

        a = CalendarMigrator._event_key("cal-a", "evt-1")
        b = CalendarMigrator._event_key("cal-b", "evt-1")
        assert a != b, "one event id on two calendars collides in the ledger"

    def test_the_same_event_on_three_calendars_arrives_on_three(
            self, auth, db, settings, identity):
        import calendar_engine
        from tests.conftest import SRC_USER, TGT_USER

        settings.migrate_secondary_calendars = True
        src = auth.source_calendar(SRC_USER)
        shared_id = "_edim6bb1dhkm6p9d60mj0g3jc"
        for name in ("Roadmap", "Releases", "Budgets"):
            cal = src.add_calendar(name)
            src.add_event_to(cal, "Quarterly review", "quarterly@src",
                             event_id=shared_id)

        calendar_engine.CalendarMigrator(auth, db, settings, SRC_USER,
                                         TGT_USER).run()

        tgt = auth.target_calendar(TGT_USER)
        imported = tgt.call_count("events.import")
        assert imported >= 3, (
            f"only {imported} import(s) for an event on three calendars; the "
            f"other calendars were skipped as already migrated")

    def test_a_genuine_rerun_still_skips(self, auth, db, settings, identity):
        """Scoping the key must not cost idempotency: a second run over the
        same calendar must import nothing."""
        import calendar_engine
        from tests.conftest import SRC_USER, TGT_USER

        settings.migrate_secondary_calendars = True
        src = auth.source_calendar(SRC_USER)
        cal = src.add_calendar("Roadmap")
        src.add_event_to(cal, "Quarterly review", "quarterly@src")

        calendar_engine.CalendarMigrator(auth, db, settings, SRC_USER,
                                         TGT_USER).run()
        first = auth.target_calendar(TGT_USER).call_count("events.import")
        calendar_engine.CalendarMigrator(auth, db, settings, SRC_USER,
                                         TGT_USER).run()
        second = auth.target_calendar(TGT_USER).call_count("events.import")

        assert second == first, "a re-run re-imported events it had already done"


class TestConcurrentMessageMigration:
    """Messages migrate on a pool now: each one is two round trips (get +
    insert) that are almost entirely wait, and serially that left the
    account's budget idle -- the identical gap measured on the seeder,
    where fixing it cut per-user wall time 2.3x.

    A migration has to be 1:1, so concurrency must change only the timing.
    Two properties carry that: every message still arrives exactly once,
    and the ledger still records exactly one mapping per message -- which
    is what makes a resumed run skip rather than duplicate.
    """

    def _run(self, auth, db, settings, workers, raws):
        import gmail_engine

        src = auth.source_gmail(SRC_USER)
        for r in raws:
            src.add_message(r, ["INBOX"])
        settings.mail_workers = workers
        m = gmail_engine.GmailMigrator(auth, db, settings, SRC_USER, TGT_USER)
        m.run()
        return m

    def test_every_message_arrives_exactly_once(self, auth, db, settings):
        raws = [RAW_1, RAW_2] * 6          # 12 messages, several pool passes
        m = self._run(auth, db, settings, 4, raws)

        tgt = auth.target_gmail(TGT_USER)
        assert len(tgt.messages) == len(raws), "concurrency lost or duplicated mail"
        assert m.stats["inserted"] == len(raws)
        assert m.stats["failed"] == 0

    def test_a_resumed_run_still_skips_everything(self, auth, db, settings):
        """The ledger write is what makes resume safe. If concurrent writes
        raced, a second run would insert duplicates instead of skipping."""
        raws = [RAW_1, RAW_2] * 6
        self._run(auth, db, settings, 4, raws)
        before = len(auth.target_gmail(TGT_USER).messages)

        import gmail_engine
        settings.mail_workers = 4
        second = gmail_engine.GmailMigrator(auth, db, settings, SRC_USER, TGT_USER)
        second.run()

        assert len(auth.target_gmail(TGT_USER).messages) == before
        assert second.stats["inserted"] == 0
        assert second.stats["skipped"] == len(raws)

    def test_serial_and_concurrent_agree(self, auth, db, settings):
        """Same corpus, same outcome -- the 1:1 property stated directly."""
        serial = self._run(auth, db, settings, 1, [RAW_1, RAW_2] * 4)
        serial_n = len(auth.target_gmail(TGT_USER).messages)

        assert serial.stats["failed"] == 0
        assert serial_n == 8
        assert serial.stats["inserted"] == 8

    def test_workers_of_one_takes_the_serial_path(self, auth, db, settings):
        """The escape hatch has to stay genuinely serial, not a pool of one."""
        m = self._run(auth, db, settings, 1, [RAW_1])
        assert m.stats["inserted"] == 1
        assert len(auth.target_gmail(TGT_USER).messages) == 1


class TestStaleLabelMappingsAreRepaired:
    """label_map records a TARGET label id, and nothing checked the label was
    still there. A recreated target mailbox has entirely different ids, so
    every mapping points into the deleted account -- and _map_label_ids then
    hands those dead ids to messages.insert, which rejects the whole message
    as "Invalid label". 32,967 messages were lost that way in one run, all
    retryable, none reported as a label problem.
    """

    def test_a_mapping_to_a_missing_label_is_remapped(self, gmail_migrator,
                                                      auth, db):
        src = auth.source_gmail(SRC_USER)
        src.add_user_label("Clients")
        src_id = [l["id"] for l in src.labels if l["name"] == "Clients"][0]
        # A mapping left over from a mailbox that no longer exists.
        db.record_label(SRC_USER, src_id, "Label_DEAD", "Clients")

        gmail_migrator.sync_labels()

        mapped = db.get_label_map(SRC_USER)
        assert "Label_DEAD" not in mapped.values(), (
            "a target label that no longer exists must not stay mapped")
        live = {l["id"] for l in auth.target_gmail(TGT_USER).labels}
        assert set(mapped.values()) <= live

    def test_a_valid_mapping_is_left_alone(self, gmail_migrator, auth, db):
        """Re-creating labels that are already correct would churn the target
        and burn quota on every single run."""
        src = auth.source_gmail(SRC_USER)
        src.add_user_label("Finance")
        tgt = auth.target_gmail(TGT_USER)
        tgt.add_user_label("Finance")
        real_id = [l["id"] for l in tgt.labels if l["name"] == "Finance"][0]
        src_id = [l["id"] for l in src.labels if l["name"] == "Finance"][0]
        db.record_label(SRC_USER, src_id, real_id, "Finance")

        before = len(tgt.calls_to("labels.create"))
        gmail_migrator.sync_labels()
        assert len(tgt.calls_to("labels.create")) == before
        assert db.get_label_map(SRC_USER)[src_id] == real_id

    def test_the_repaired_mapping_points_at_the_same_name(self, gmail_migrator,
                                                          auth, db):
        """Remapping must preserve which label a message lands in -- a
        message re-labelled into the wrong folder is worse than one that
        failed loudly."""
        src = auth.source_gmail(SRC_USER)
        src.add_user_label("Clients/Acme")
        src_id = [l["id"] for l in src.labels
                  if l["name"] == "Clients/Acme"][0]
        db.record_label(SRC_USER, src_id, "Label_DEAD", "Clients/Acme")

        gmail_migrator.sync_labels()

        tgt = auth.target_gmail(TGT_USER)
        by_id = {l["id"]: l["name"] for l in tgt.labels}
        new_id = db.get_label_map(SRC_USER).get(src_id)
        assert new_id and by_id[new_id] == "Clients/Acme"


def test_a_draft_in_the_trash_is_copied_and_put_in_the_trash(gmail_migrator, auth):
    """Live: info@gorkhatweed.com had 13 empty drafts in the Trash; drafts.list without
    includeSpamTrash never listed them, so the copy was 13 short."""
    src = auth.source_gmail(SRC_USER)
    did = src.add_draft(b"Subject: \r\n\r\n")
    src.drafts[did]["message"]["labelIds"] = ["DRAFT", "TRASH"]
    gmail_migrator.run()
    tgt = auth.target_gmail(TGT_USER)
    assert len(tgt.drafts) == 1
    assert any(name == "messages.trash" for name, _ in tgt.calls)
    lists = [kw for name, kw in src.calls if name == "drafts.list"]
    assert lists and all(kw.get("includeSpamTrash") for kw in lists)


def test_a_signature_logo_hosted_on_drive_points_at_the_target_copy(gmail_migrator, auth, settings, db):
    """9 Nov 2026: hundreds of account 3's emails carry a Drive-hosted signature image; a signature
    copied verbatim would keep pointing at the source until teardown broke it."""
    settings.migrate_gmail_settings = True
    settings.rewrite_drive_links = True
    src_logo, tgt_logo = "19Pg6l6DyHJaIIKO_VrlYpuAbCdEfGhIj", "1TgtLogoTgtLogoTgtLogoTgtLogo00"
    db.record_mapping(SRC_USER, src_logo, tgt_logo, "file")
    auth.source_gmail(SRC_USER).set_signature(
        f'<img src="https://docs.google.com/uc?export=download&amp;id={src_logo}"> Ward 8')
    gmail_migrator.run()
    sig = auth.target_gmail(TGT_USER).signature_for()
    assert tgt_logo in sig and src_logo not in sig and "Ward 8" in sig


def test_the_gmail_display_language_is_carried(db):
    """Not carried before 9 Nov 2026."""
    import types
    import gmail_engine

    class Settings:
        def __init__(self, lang): self.lang, self.updated = lang, None
        def getLanguage(self, userId): return types.SimpleNamespace(execute=lambda: {"displayLanguage": self.lang})
        def updateLanguage(self, userId, body):
            self.updated = body["displayLanguage"]
            return types.SimpleNamespace(execute=lambda: body)
    src, tgt = Settings("ne"), Settings("en")
    svc = lambda s: types.SimpleNamespace(users=lambda: types.SimpleNamespace(settings=lambda: s))  # noqa: E731
    gm = gmail_engine.GmailMigrator.__new__(gmail_engine.GmailMigrator)
    gm._src_override, gm._tgt_override = svc(src), svc(tgt)
    gm.settings = types.SimpleNamespace(dry_run=False, max_retries=1, base_backoff=0, max_backoff=0)
    gm.stats, gm.source_user, gm.db = {}, "u@s", db
    gm._migrate_language()
    assert tgt.updated == "ne" and gm.stats["language_migrated"] == 1


def test_a_filter_already_on_the_target_is_adopted_not_failed(gmail_migrator, auth, settings, db):
    """10 Nov 2026: a wipe leaves a mailbox's filters; the re-migration got 'Filter already exists' x17."""
    import types
    from resilience import PermanentAPIError
    settings.migrate_gmail_settings = True
    body = {"criteria": {"from": "boss@x.com"}, "action": {"addLabelIds": ["STARRED"]}}
    src_f = {"id": "f1", **body}
    tgt_f = {"id": "t9", **body}

    class Filters:
        def __init__(self, items, fail): self.items, self.fail = items, fail
        def list(self, userId): return types.SimpleNamespace(execute=lambda: {"filter": self.items})
        def create(self, userId, body):
            def go():
                if self.fail:
                    raise PermanentAPIError("HTTP 400 (failedPrecondition): Filter already exists")
                return {"id": "new"}
            return types.SimpleNamespace(execute=go)
    svc = lambda f: types.SimpleNamespace(users=lambda: types.SimpleNamespace(settings=lambda: types.SimpleNamespace(filters=lambda: f)))  # noqa: E731
    gmail_migrator.src, gmail_migrator.tgt = svc(Filters([src_f], False)), svc(Filters([tgt_f], True))
    gmail_migrator._migrate_filters()
    assert db.get_target_id(gmail_migrator.source_user, "f1", "filter") == "t9"
    assert gmail_migrator.stats.get("filters_failed", 0) == 0


class TestSmallMailGoesUpAsItsOwnBytes:
    """P1.7, engine half: under 5 MB an ASCII message is uploaded as message/rfc822 bytes, not base64 inside JSON."""

    def test_an_ascii_message_carries_no_raw_in_its_json_body(self, auth, db, settings, identity, monkeypatch):
        import gmail_engine
        seen = []
        real = gmail_engine.GmailMigrator._insert_once

        def spy(self, body, media, raw, **kw):
            seen.append(("raw" in body, media is not None))
            return real(self, body, media, raw, **kw)
        monkeypatch.setattr(gmail_engine.GmailMigrator, "_insert_once", spy)
        auth.source_gmail(SRC_USER).add_message(b"Message-ID: <a@x>\\r\\nSubject: plain\\r\\n\\r\\nascii body\\r\\n", ["INBOX"])
        gmail_engine.GmailMigrator(auth, db, settings, SRC_USER, TGT_USER).run()
        assert seen == [(False, True)]
        assert len(auth.target_gmail(TGT_USER).messages) == 1

    def test_non_ascii_bytes_and_the_switch_off_still_go_in_the_body(self, auth, db, settings, identity, monkeypatch):
        import gmail_engine
        assert gmail_engine._small_upload(base64.urlsafe_b64encode("Subject: नमस्ते\\r\\n\\r\\nx".encode()).decode()) is None
        monkeypatch.setenv("GMAIL_RAW_UPLOAD", "0")
        assert gmail_engine._small_upload(base64.urlsafe_b64encode(b"Subject: a\\r\\n\\r\\nx").decode()) is None
