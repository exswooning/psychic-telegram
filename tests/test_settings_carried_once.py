"""A setting carried once is the person's own in the new account (lesson 204). Every catch-up used to write the old
account's signature, auto-reply, forwarding, delegates and calendar colours over what they had chosen there since."""
import pytest

import reset_drive_ledger
import undo_migration
from calendar_engine import CalendarMigrator
from db import bulk_seed_identities
from gmail_engine import GmailMigrator
from tests.conftest import SRC_USER, TGT_USER

BOB, NEW_BOB = "bob@tenanta.com", "bob@tenantb.com"


@pytest.fixture
def pair(auth, db, settings, identity):
    """The person's old and new mailbox, and what one catch-up does to the new one."""
    bulk_seed_identities(db, [(BOB, NEW_BOB)])

    def catch_up(to=TGT_USER):
        return GmailMigrator(auth, db, settings, SRC_USER, to).run_settings()
    return auth.source_gmail(SRC_USER), auth.target_gmail(TGT_USER), catch_up


def test_a_signature_and_a_name_made_in_the_new_account_stay(pair):
    old, new, catch_up = pair
    old.set_signature("<b>Alice</b>, Sales")
    old.send_as[0]["displayName"] = "Alice at Work"
    catch_up()
    assert (new.signature_for(), new.send_as[0]["displayName"]) == ("<b>Alice</b>, Sales", "Alice at Work")
    new.send_as[0].update(signature="<i>Alice</i>, Marketing", displayName="Alice M.")
    catch_up()
    old.set_signature("<b>Alice</b>, Sales, on leave")      # even when the old one changes afterwards
    catch_up()
    assert (new.signature_for(), new.send_as[0]["displayName"]) == ("<i>Alice</i>, Marketing", "Alice M.")


def test_a_signature_changed_in_the_old_account_follows(pair):
    old, new, catch_up = pair
    old.set_signature("<b>Alice</b> &amp; Co")
    catch_up()
    new.send_as[0]["signature"] = '<div dir="ltr"><b>Alice</b>\n &amp;&nbsp;Co</div>'      # Gmail tidies what it is given
    old.set_signature("<b>Alice</b> &amp; Sons")
    catch_up()
    assert new.signature_for() == "<b>Alice</b> &amp; Sons"


def test_a_logo_put_back_by_hand_stays(pair):
    """Bitport asks for it: over Gmail's limit, an embedded logo is dropped and the person is told to add it again."""
    old, new, catch_up = pair
    old.set_signature('<b>Alice</b> <img src="data:image/png;base64,' + "A" * 12_000 + '">')
    catch_up()
    new.send_as[0]["signature"] += '<img src="https://x/logo.png">'
    catch_up()
    assert "logo.png" in new.signature_for()


def test_an_empty_signature_is_filled_also_on_the_address_a_domain_switch_makes(auth, pair):
    old, new, catch_up = pair
    old.set_signature("<b>Alice</b>")
    catch_up()
    new.set_signature("")
    catch_up()
    assert new.signature_for() == "<b>Alice</b>"
    after = auth.target_gmail("alice@moved.example")          # a new primary address, with none (lesson 89)
    catch_up(to="alice@moved.example")
    assert after.signature_for() == "<b>Alice</b>"
    theirs = auth.target_gmail("alice@again.example")
    theirs.set_signature("My own")
    catch_up(to="alice@again.example")
    assert theirs.signature_for() == "My own"


@pytest.mark.parametrize("where, first, mine, later", [
    ("vacation_settings", {"enableAutoReply": True, "responseSubject": "Away"}, {"enableAutoReply": False},
     {"enableAutoReply": True, "responseSubject": "Away till Monday"}),
    ("imap_settings", {"enabled": True}, {"enabled": False}, {"enabled": True, "expungeBehavior": "archive"}),
    ("pop_settings", {"accessWindow": "allMail"}, {"accessWindow": "disabled"}, {"accessWindow": "fromNowOn"}),
    ("language_settings", {"displayLanguage": "ne"}, {"displayLanguage": "en"}, {"displayLanguage": "hi"}),
])
def test_what_the_person_chose_since_stays_until_the_old_account_changes(pair, where, first, mine, later):
    old, new, catch_up = pair
    setattr(old, where, first)
    catch_up()
    assert getattr(new, where) == first
    setattr(new, where, mine)
    catch_up()
    assert getattr(new, where) == mine
    setattr(old, where, later)
    catch_up()
    assert getattr(new, where) == later


def test_an_auto_reply_off_and_on_again_in_the_old_account_follows(pair):
    old, new, catch_up = pair
    away = {"enableAutoReply": True, "responseSubject": "Away"}
    for on in (True, False, True):
        old.vacation_settings = {**away, "enableAutoReply": on}
        catch_up()
        assert bool(new.vacation_settings.get("enableAutoReply")) is on


def test_forwarding_switched_off_in_the_old_account_stops_on_the_copy_and_only_ours(pair):
    old, new, catch_up = pair
    on = {"enabled": True, "emailAddress": BOB, "disposition": "leaveInInbox"}
    old.forwarding_addresses, old.auto_forwarding = [{"forwardingEmail": BOB}], on
    catch_up()
    assert new.auto_forwarding == {**on, "emailAddress": NEW_BOB}
    old.auto_forwarding = {"enabled": False}
    catch_up()
    assert new.auto_forwarding == {"enabled": False}
    old.auto_forwarding = on
    catch_up()
    theirs = new.auto_forwarding = {"enabled": True, "emailAddress": "carol@tenantb.com"}
    old.auto_forwarding = {"enabled": False}
    catch_up()
    assert new.auto_forwarding == theirs


def test_a_delegate_taken_off_the_new_mailbox_is_not_let_back_in(pair):
    old, new, catch_up = pair
    old.mailbox_delegates, old.forwarding_addresses = [{"delegateEmail": BOB}], [{"forwardingEmail": BOB}]
    catch_up()
    assert [d["delegateEmail"] for d in new.mailbox_delegates] == [NEW_BOB]
    new.mailbox_delegates, new.forwarding_addresses = [], []
    catch_up()
    assert new.mailbox_delegates == [] and new.forwarding_addresses == []


def test_a_dry_run_sets_nothing(pair, settings):
    """It switched the auto-reply on and gave a colleague the mailbox."""
    old, new, catch_up = pair
    settings.dry_run = True
    old.set_signature("<b>Alice</b>")
    old.vacation_settings, old.imap_settings = {"enableAutoReply": True, "responseSubject": "Away"}, {"enabled": True}
    old.mailbox_delegates, old.forwarding_addresses = [{"delegateEmail": BOB}], [{"forwardingEmail": BOB}]
    old.auto_forwarding = {"enabled": True, "emailAddress": BOB}
    assert catch_up()["signatures"] == 1
    assert not [name for name, _ in new.calls if not name.endswith(".list") and ".get" not in name]


def test_a_calendars_colour_chosen_in_the_new_account_stays(auth, db, settings, identity):
    old, new = auth.source_calendar(SRC_USER), auth.target_calendar(TGT_USER)
    old.primary_entry.update(backgroundColor="#ff0000", foregroundColor="#000000")

    def colour_after_a_catch_up():
        CalendarMigrator(auth, db, settings, SRC_USER, TGT_USER).run(delta=True)
        return new.list_settings[TGT_USER]["backgroundColor"]
    assert colour_after_a_catch_up() == "#ff0000"
    new.list_settings[TGT_USER]["backgroundColor"] = "#00ff00"
    assert colour_after_a_catch_up() == "#00ff00"
    old.primary_entry["backgroundColor"] = "#0000ff"
    assert colour_after_a_catch_up() == "#0000ff"


def test_a_reset_forgets_the_settings_of_its_own_service_only(db, pair):
    old, new, catch_up = pair
    old.imap_settings = {"enabled": True}
    catch_up()
    db.setting_carried(SRC_USER, "calendar:c1", "red")
    for service, mail_due, look_due in (("drive", False, False), ("calendar", False, True), ("gmail", True, True)):
        reset_drive_ledger.reset_service_ledger(db, SRC_USER, (service,))
        assert db.setting_due(SRC_USER, "gmail:imap", {"enabled": True}) is mail_due, service
        assert db.setting_due(SRC_USER, "calendar:c1", "red") is look_due, service
    catch_up()
    undo_migration.reset_ledger_for_users(db, [(SRC_USER, TGT_USER)])
    assert db.setting_due(SRC_USER, "gmail:imap", {"enabled": True})
