"""people_left.py: somebody whose account is switched off, deleted or given another address, on either side, while the migration
goes on (lessons 226, 227). Through the start of a run as main makes it; both Workspaces are test_switch_addresses' directories,
which keep Google's rules."""
import contextlib
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from google.auth.exceptions import RefreshError

import client_report
import control_plane_db as cpdb
import domain_rename
import main
import migration_map
import next_actions
import oauth_store
import parity_gate
import people_left
import source_guard
import status_view
import tenant_verify
import verification_repairs
import webui_spa
from config import Settings
from db import MigrationDB
from tests.test_switch_addresses import AID, _old_side_lets_go, _refusal, day  # noqa: F401 - the fixture
from tests.test_user_signin import id_token

BOSS, ROHAN, NINA = "boss@x.example", "rohan@x.example", "nina@x.example"
NEW_ROHAN = "rohan.b@new.x.example"
ALL = {"drive", "gmail", "calendar", "contacts", "tasks"}
SINCE = datetime(2026, 12, 26, 10, tzinfo=timezone.utc)      # when `day`'s only full run started


@pytest.fixture
def run(day, monkeypatch):  # noqa: F811
    """One run, up to its passes: whom each would take, whose new account is made sure of, how many days it looks back."""
    d = MigrationDB(day.ledger)
    for who in (BOSS, ROHAN):
        d.record_mapping(who, f"f-{who}", f"t-{who}", "file")
        d.mark_services_done(who, ALL)
        d.set_identity_status(who, "DONE")
    st = Settings(account_id=AID)
    with cpdb.rw() as c:
        c.executemany("INSERT INTO run_events(at, account_id, job_name, event, pid, rc) VALUES (?,?,'migrate',?,6,?)",
                      [("2026-12-26T10:00:00.000Z", AID, "started", None), ("2026-12-26T11:00:00.000Z", AID, "finished", 0)])
    for name, stub in {"_registered": lambda *a: contextlib.nullcontext(), "_gate_on_delegation": lambda s: None,
                       "_gate_on_source": lambda *a: None, "_say_source_access": lambda s: None,
                       "_memory_watchdog": lambda *a, **k: None, "_metrics_flusher": lambda *a, **k: None,
                       "_heartbeat": lambda *a: None, "_before_passes": lambda *a, **k: None,
                       "_after_drive": lambda *a: None, "_groups_due": lambda db: False}.items():
        monkeypatch.setattr(main, name, stub)
    monkeypatch.setattr("readiness.gate", lambda s: None)
    monkeypatch.setattr(main.memtrace, "start", lambda: None)
    seen = SimpleNamespace(people=[], accounts=[], days=None, subscribed=[])
    monkeypatch.setattr("calendar_engine.CalendarMigrator", lambda a, d, s, who, to: SimpleNamespace(
        sync_subscriptions=lambda: seen.subscribed.append(who) or 0))
    monkeypatch.setattr(main, "_ensure_target_accounts", lambda a, s, pairs, **k: seen.accounts.extend(p[0] for p in pairs))

    def one_pass(auth, db, settings, one, delta, days, only):
        seen.people, seen.days = [p[0] for p in main._pass_user_pairs(db, settings, one, delta, only)], days
        return []
    monkeypatch.setattr(main, "_run_pass", one_pass)

    def go(delta=True, services=ALL, days=2, only=None):
        seen.people, seen.accounts, seen.subscribed, seen.days = [], [], [], None
        main._run_with_memory_pause(day.auth, d, st, set(services), delta=delta, delta_days=days, only=only)
        return seen
    yield SimpleNamespace(go=go, db=d, st=st, day=day)
    d.close()


def _said():
    with cpdb.ro() as c:
        return [tuple(r) for r in c.execute(
            "SELECT status, occurrences, summary FROM incidents WHERE fingerprint LIKE '%:left' ORDER BY id")]


def _row(run, who):
    return dict(run.db.conn.execute("SELECT * FROM identity_map WHERE source_email=?", (who,)).fetchone())


def _days_since_the_full_run():
    return min(90, (datetime.now(timezone.utc) - SINCE).days + 2)


@pytest.mark.parametrize("how", ["off", "archived"])
def test_who_is_switched_off_is_left_out_said_once_and_gone_on_with_when_back(run, how):
    assert run.go().people == [BOSS, ROHAN] and _said() == []
    getattr(run.day.old, how).add(ROHAN)
    got = run.go()
    assert got.people == got.accounts == got.subscribed == [BOSS] and got.days == 2         # everyone else as ever
    (status, times, said), = _said()
    assert (status, times) == ("open", 1)
    assert said.startswith("rohan@x.example is switched off in the old Workspace. Every run leaves this person out now and "
                           "goes on for everyone else. What was migrated until 26 Dec 2026 stays in the new Workspace.")
    assert "If they left, nothing needs doing: close this problem. If not, switch the account on again (" in said
    assert "20 days" not in said and "User map" not in said                       # only what fits what happened
    run.go()
    run.go(delta=False)
    assert _said()[0][1] == 1 and run.go().people == [BOSS]                       # nor said again

    getattr(run.day.old, how).clear()
    got = run.go()
    assert got.people == [BOSS, ROHAN] and got.days == _days_since_the_full_run()
    assert _said()[0][0] == "resolved" and _row(run, ROHAN)["notes"] == ""
    assert run.go().days == 2


def test_a_catch_up_of_files_alone_does_not_end_the_days_they_were_away(run):
    run.go()
    run.day.old.off.add(ROHAN)
    run.go()
    run.day.old.off.clear()
    got = run.go(services={"drive"})
    assert got.people == [BOSS] and got.days == 2 and _said()[0][0] == "open"     # it reads no mail: the next whole one does
    got = run.go()
    assert got.people == [BOSS, ROHAN] and got.days == _days_since_the_full_run()


def test_a_full_run_reads_the_mail_and_calendar_of_who_is_back_whole(run):
    run.go()
    run.day.old.off.add(ROHAN)
    run.go()
    run.day.old.off.clear()
    assert run.go(delta=False).people == [ROHAN]                                  # it opens nobody else who is finished
    assert run.db.services_done(ROHAN) == {"drive", "contacts", "tasks"} and run.db.services_done(BOSS) == ALL


def test_an_account_deleted_in_the_new_workspace_is_not_made_again(run):
    run.go()
    key, theirs = run.day.new.find(NEW_ROHAN)
    del run.day.new.all[key]
    got = run.go()
    assert got.people == got.accounts == [BOSS]
    said = _said()[0][2]
    assert said.startswith("rohan.b@new.x.example was deleted in the new Workspace.") and "within 20 days" in said
    assert "connect them to it on the User map page" in said and "stays in the new Workspace" not in said
    run.day.new.all["C_NEW-9"] = {"what": "users", "main": NEW_ROHAN, "aliases": []}      # a colleague gets the address
    assert run.go(delta=False).people == [] and _row(run, ROHAN)["entity_type"] == "left"
    assert "another account has the address now" in _row(run, ROHAN)["notes"]
    assert "take them off that page, save, and connect them again" in _said()[0][2]
    del run.day.new.all["C_NEW-9"]
    run.day.new.all[key] = theirs                                                 # brought back: the same account
    assert run.go().people == [BOSS, ROHAN] and _said()[0][0] == "resolved"


def test_an_account_emptied_and_made_again_is_theirs(run):
    """A wiped new Workspace, or taken off the User map and connected again: nothing of theirs is there under the old id."""
    run.go()
    del run.day.new.all[run.day.new.find(NEW_ROHAN)[0]]
    with run.db.write() as c:
        c.execute("DELETE FROM id_mapping WHERE source_user=?", (ROHAN,))
    run.db.reopen_identity(ROHAN)
    assert run.go(delta=False).people == [ROHAN]
    run.day.new.all["C_NEW-9"] = {"what": "users", "main": NEW_ROHAN, "aliases": []}      # what that run makes
    run.db.record_mapping(ROHAN, "f1", "t1", "file")
    assert run.go().people == [BOSS, ROHAN] and _said() == []


def test_an_account_already_gone_at_the_first_look(run):
    """A migration from before account_ids: nothing says which account the address was, only that nobody has it."""
    del run.day.old.all[run.day.old.find(ROHAN)[0]]
    assert run.go().people == [BOSS] and "rohan@x.example was deleted in the old Workspace" in _said()[0][2]


def test_a_new_account_deleted_later_is_said_although_they_had_left_already(run):
    run.go()
    run.day.old.off.add(ROHAN)
    run.go()
    del run.day.new.all[run.day.new.find(NEW_ROHAN)[0]]
    run.go()
    (status, times, said), = _said()
    assert (status, times) == ("open", 2) and "rohan@x.example is switched off in the old Workspace and rohan.b@" in said


def test_nobody_is_left_out_for_a_licence_google_says_nothing_about(run, monkeypatch):
    """An Education Workspace's licences are not on the list Bitport can read, and a list that cannot be read names nobody."""
    def google(says):
        monkeypatch.setattr("tenant_inventory.licenses", says)
        return people_left.no_licence(run.db, run.st, ROHAN, NEW_ROHAN)
    assert google(lambda *_: ({}, "")) == google(lambda *_: ({}, "HTTP 403")) == google(lambda *_: 1 / 0) == ""
    assert google(lambda *_: ({NEW_ROHAN: "Business"}, "")) == ""
    why = google(lambda *_: ({"boss@new.x.example": "Business"}, ""))
    assert why == f"{NEW_ROHAN} has no licence in the new Workspace"      # it had one: the email is there
    people_left.leave_out(run.db, run.st, ROHAN, why)
    assert run.go().people == [BOSS] and "give the account a licence again" in _said()[0][2]
    google(lambda *_: ({}, "HTTP 403"))
    assert run.go().people == [BOSS] and _said()[0][0] == "open"      # not known is not "there is one again"
    google(lambda *_: ({NEW_ROHAN: "Business"}, ""))
    got = run.go()
    assert got.people == [BOSS, ROHAN] and got.days == _days_since_the_full_run() and _said()[0][0] == "resolved"


def test_who_has_not_been_migrated_yet_is_tried_by_a_full_run(run):
    """Their first run makes the new account, and says itself what it could not read."""
    with run.db.write() as c:
        c.execute("INSERT INTO identity_map(source_email, target_email) VALUES (?,'nina@new.x.example')", (NINA,))
    run.day.old.all["C_OLD-9"] = {"what": "users", "main": NINA, "aliases": []}
    run.day.old.off.add(NINA)
    assert run.go(delta=False).people == [NINA] and _said() == []
    run.day.old.off.clear()
    assert run.go().people == [BOSS, NINA, ROHAN] and _said() == []               # no account there yet is not a deleted one


def _broken(calls):
    raise _refusal(503, "The service is currently unavailable.")


@pytest.mark.parametrize("what", ["everyone at once", "a list without the admin", "Google does not say", "not to be said"])
def test_nobody_is_left_out_on_a_guess(run, monkeypatch, what):
    run.go()
    if what == "everyone at once":
        run.day.old.off |= {BOSS, ROHAN}
    elif what == "a list without the admin":
        run.day.old.all.clear()
    elif what == "Google does not say":
        del run.day.old.all[run.day.old.find(ROHAN)[0]]
        monkeypatch.setattr("tests.test_switch_addresses.Calls.get",
                            lambda self, **k: SimpleNamespace(execute=lambda num_retries=0: _broken(self)))
    else:
        run.day.old.off.add(ROHAN)
        monkeypatch.setattr(domain_rename, "_incident", lambda *a, **k: _broken(None))
    assert run.go().people == [BOSS, ROHAN] and _said() == []


def test_another_address_in_the_old_workspace_is_followed(run):
    with run.db.write() as c:
        c.execute("INSERT INTO identity_map(source_email, target_email) VALUES ('sri.rohan@x.example','sri.rohan@new.x.example')")
    run.day.old.all["C_OLD-9"] = {"what": "users", "main": "sri.rohan@x.example", "aliases": []}
    run.day.new.all["C_NEW-9"] = {"what": "users", "main": "sri.rohan@new.x.example", "aliases": []}
    run.db.log_audit(ROHAN, f"f1:{ROHAN}", "acl", "SUCCESS", "")
    run.go()
    run.day.old.rename(ROHAN, "rohan.k@x.example")
    assert run.go(only=[ROHAN]).people == ["rohan.k@x.example"]                    # a run started for them, by the address so far
    assert run.go().people == [BOSS, "rohan.k@x.example", "sri.rohan@x.example"] and _said() == []      # another person's stays
    assert run.db.mapped_ids("rohan.k@x.example", ("file",)) == {f"f-{ROHAN}": f"t-{ROHAN}"}
    assert run.db.resolve_identity(ROHAN) == run.db.resolve_identity("rohan.k@x.example") == NEW_ROHAN  # an old event's guest
    assert run.go().people == [BOSS, "rohan.k@x.example", "sri.rohan@x.example"]
    run.day.old.off.add("rohan.k@x.example")
    assert run.go().people == [BOSS, "sri.rohan@x.example"]


def test_another_address_in_the_new_workspace_is_followed(run):
    run.go()
    run.day.new.rename(NEW_ROHAN, "r@new.x.example")
    got = run.go()
    assert got.people == got.accounts == [BOSS, ROHAN] and _row(run, ROHAN)["target_email"] == "r@new.x.example"
    assert _said() == []


def test_two_people_whose_addresses_moved_on_by_one(run):
    run.go()
    run.day.old.rename(BOSS, "old.boss@x.example")
    run.day.old.find("old.boss@x.example")[1]["aliases"].clear()
    run.day.old.rename(ROHAN, BOSS)                                               # Rohan is the boss now
    run.st.source_admin = "old.boss@x.example"
    assert run.go().people == [BOSS, "old.boss@x.example"] and _said() == []
    assert (_row(run, BOSS)["target_email"], _row(run, "old.boss@x.example")["target_email"]) == (NEW_ROHAN, "boss@new.x.example")


def test_a_domain_switch_leaves_nobody_out(run):
    """Half way through it every address is on another domain, and domain_rename follows them all at once."""
    run.go()
    _old_side_lets_go(run.day)
    run.st.source_admin = "boss@old.x.example"
    assert run.go().people == [BOSS, ROHAN] and _said() == []
    run.day.new.domains.add("x.example")
    for h in list(run.day.new.all.values()):
        run.day.new.rename(h["main"], h["main"].replace("@new.x.", "@x."))
    run.st.target_admin = BOSS
    assert run.go().people == [BOSS, ROHAN] and _said() == []
    with run.db.write() as c:
        domain_rename._rewrite(c, [{"side": "source", "from_domain": "x.example", "to_domain": "old.x.example"},
                                   {"side": "target", "from_domain": "new.x.example", "to_domain": "x.example"}], True)
    run.st.source_domain, run.st.target_domain = "old.x.example", "x.example"
    assert run.go().people == ["boss@old.x.example", "rohan@old.x.example"] and _said() == []
    run.day.old.off.add("rohan@old.x.example")
    assert run.go().people == ["boss@old.x.example"]


def test_every_page_and_check_goes_on_without_them(run):
    run.go()
    for who in (BOSS, ROHAN):
        run.db.save_user_verification(who, "gmail", "INCOMPLETE", 0, 0, None, {"errors": ["invalid_grant"]})
    verification_repairs.enable(run.db, operator=True)
    assert verification_repairs.due_users(run.db) == [BOSS, ROHAN]
    run.db.log_audit(ROHAN, "m1", "message", "FAILED", "invalid_grant: Invalid email or User ID")
    source_guard.ensure_tables(run.db)
    with run.db.write() as c:
        c.executemany("INSERT INTO source_guard_snapshot VALUES (?,'2026-12-26T10:00:00Z','{}')", [(BOSS,), (ROHAN,)])
    run.day.old.off.add(ROHAN)
    run.go()
    why, conn = "rohan@x.example is switched off in the old Workspace", run.db.conn

    seen = status_view.build(run.db)                                               # Status: counted in nothing, listed
    assert seen["accounts"]["total"] == seen["accounts"]["moved"] == 1
    assert [(r["user"], r["status"], r["note"]) for r in seen["accountList"]][-1] == ("rohan", "Left out", why)
    row = next(u for u in webui_spa.users_payload(conn, 1) if u["currentOperation"].startswith("Left out"))      # People
    assert (row["status"], row["currentOperation"]) == ("paused", f"Left out: {why}")
    assert any(r[0] == ROHAN and r[2] == f"Left out: {why}" for r in client_report.collect(conn)["per_user"])      # the report
    people = {p["source"]: p["status"] for p in migration_map.build(conn, "x.example", False)["people"]}
    assert people == {BOSS: "in the migration", ROHAN: "left out: their account is gone or switched off"}

    assert not [d for d in parity_gate.assess(conn)["differences"] if d["user"] == ROHAN]                              # the verdict
    assert verification_repairs.due_users(run.db) == [BOSS]                                                        # repairs
    read = []
    source_guard.check(None, run.st, run.db, "id", read=lambda a, s, u: read.append(u) or {"files": {}, "counts": {}, "errors": {}},
                       audit_fn=lambda *a: {})
    assert read == [BOSS]                                                                                          # the guard
    tenant = tenant_verify.TenantCheck(run.day.auth, run.db, run.st)
    tenant._users = lambda side: {a: {"primaryEmail": a, "name": {"givenName": "A", "familyName": "B"}} for a in
                                  ((BOSS, ROHAN) if side == "source" else ("boss@new.x.example",))}
    assert [d["item"] for d in tenant.users()["differences"]] == []                                                # the people
    with run.db.write() as c:
        c.execute("UPDATE identity_map SET status='PENDING' WHERE entity_type='left'")
    assert not [a for a in next_actions.assess(run.db, run.st) if "never run" in str(a)]                           # what is next


# -- shares that went with an old account (lesson 246) ---------------------------------------------------------------
TEAM, NEW_TEAM = "team@x.example", "team@new.x.example"


def _ended(run, *who):
    """What a run that starts now makes of access the old Workspace no longer names."""
    run.db.__dict__.pop("_not_ended", None)
    return [people_left.ended_there(run.day.auth, run.db, run.st, w) for w in who]


@pytest.mark.parametrize("old, new", [(ROHAN, NEW_ROHAN), (TEAM, NEW_TEAM)], ids=["a person", "a group"])
def test_a_share_somebody_ended_and_one_that_went_with_the_old_account(run, old, new):
    run.go()
    ws = run.day.old
    assert _ended(run, old, new) == [True, True]
    ws.off.add(old)                                                               # switched off: still named on every share
    was = ws.find(old)
    del ws.all[was[0]]
    assert _ended(run, old, new) == [False, False]
    assert _ended(run, "partner@agency.example", "new.x.example", "") == [True] * 3      # nobody of the old Workspace
    ws.all["C_OLD-9"] = was[1]                                                    # its address is another account's now
    assert _ended(run, old) == [old == TEAM], "a person is known by the permanent id"


def test_half_way_through_a_switch_they_are_the_same_people(run):
    """On that day people get their address on the other domain one by one, the admin perhaps last, and every share in the old
    Workspace names them by it at once. Each of them was an outsider then: let in under the old Workspace's address, and
    their own access in the new one taken away until the switch was done."""
    now = "rohan@old.x.example"
    run.go()
    run.day.old.rename(ROHAN, now)
    assert _ended(run, NEW_ROHAN) == [False]                                      # renamed while a run is on
    assert run.go().people == [BOSS, ROHAN] and _said() == []
    assert run.db.resolve_identity(now) == run.db.resolve_identity(ROHAN) == NEW_ROHAN
    assert _ended(run, NEW_ROHAN, now) == [True, True]
    assert [p["source"] for p in migration_map.build(run.db.conn, "x.example", False)["people"]] == [BOSS, ROHAN]
    with run.db.write() as c:                                                     # and it is no obstacle to the switch
        domain_rename._rewrite(c, [{"side": "source", "from_domain": "x.example", "to_domain": "old.x.example"}], True)
    run.db._identity_cache = None
    assert run.db.resolve_identity(now) == NEW_ROHAN and not run.db.conn.execute("SELECT 1 FROM colleague_map").fetchone()


def test_two_old_accounts_that_became_one(run):
    with run.db.write() as c:
        c.execute("INSERT INTO identity_map(source_email, target_email) VALUES (?,?)", (NINA, NEW_ROHAN))
    assert _ended(run, NEW_ROHAN, ROHAN, NINA) == [False, True, False]             # Nina never had one there


def test_whether_it_was_ended_is_not_guessed(run, monkeypatch):
    run.day.old.no_groups = True                                                  # that permission was not given
    del run.day.old.all[run.day.old.find(TEAM)[0]]
    assert _ended(run, ROHAN, TEAM) == [True, None]
    monkeypatch.setattr("tests.test_switch_addresses.Calls.get",
                        lambda self, **k: SimpleNamespace(execute=lambda num_retries=0: _broken(self)))
    assert _ended(run, ROHAN) == [None]


def test_without_an_administrator_only_their_own_sign_in_tells(alone, monkeypatch):
    """The sign-in itself, whatever their account has: with their Drive switched off in the old Workspace, every share with
    them that was ended stayed in the new one (lesson 322)."""
    monkeypatch.setattr(alone.day.auth, "source_drive", lambda who: pytest.fail("their Drive can be switched off"), raising=False)
    assert _ended(alone, ROHAN, NEW_ROHAN, NINA) == [True, True, True]                 # Nina: nobody this migration knows
    alone.called[ROHAN] = "rohan@elsewhere.example"                                    # has another address there now
    assert _ended(alone, ROHAN, BOSS) == [False, True]
    alone.called.clear()
    alone.google[ROHAN] = OSError("no network")
    assert _ended(alone, ROHAN) == [None] and alone.signed_in() == [BOSS, ROHAN]
    alone.google[ROHAN] = ENDED
    assert _ended(alone, ROHAN, BOSS) == [None, True] and alone.signed_in() == [BOSS]
    alone.google.clear()                                                               # and it works again
    assert _ended(alone, ROHAN) == [True] and alone.signed_in() == [BOSS, ROHAN]


# -- without an administrator of the old Workspace (lesson 274) ---------------------------------------------------------
ENDED = RefreshError("invalid_grant: Token has been expired or revoked.")
AGAIN = f"{ROHAN} has to open their sign-in link again"


@pytest.fixture
def alone(run, monkeypatch, tmp_path):
    """The same migration where each person's own sign-in is all there is. `google` holds what Google answers when one is
    used, by the sign-in itself: nothing while it works; `called`, what an account is called now."""
    st = run.st
    st.source_auth, st.source_admin, st.user_token_dir = "user", "", str(tmp_path / "user-tokens")
    run.google, run.called = {}, {}

    def refresh(self, request):
        if self.refresh_token in run.google:
            raise run.google[self.refresh_token]
        self._id_token = id_token(run.called[self.refresh_token]) if self.refresh_token in run.called else None
    monkeypatch.setattr("google.oauth2.credentials.Credentials.refresh", refresh)
    run.sign_in = lambda who, token=None: oauth_store.save_user(st.user_token_dir, who, {"refresh_token": token or who})
    run.signed_in = lambda: oauth_store.signed_in(st.user_token_dir)
    monkeypatch.setattr(run.day.auth, "source_directory", lambda: pytest.fail("there is nobody to ask"))
    run.sign_in(BOSS)
    run.sign_in(ROHAN)
    return run


@pytest.mark.parametrize("link", ["the same sign-in", "their link, opened again"])
def test_whose_sign_in_ended_is_left_out_until_it_works_again(alone, link):
    """It ended only their own part: until then the whole run failed on it at every catch-up, and they were tried anew."""
    assert alone.go().people == [BOSS, ROHAN]
    alone.google[ROHAN] = ENDED
    got = alone.go()
    assert got.people == got.accounts == got.subscribed == [BOSS] and got.days == 2
    assert _row(alone, ROHAN)["notes"] == AGAIN and _said() == []                 # the sign-in watch says it, with the link
    assert alone.signed_in() == [BOSS]                                            # nobody asks Google anything as them
    assert alone.go(delta=False).people == []                                     # nor does a full run

    if link == "the same sign-in":                                                # an app blocked by mistake, allowed again
        alone.google.clear()
    else:
        alone.sign_in(ROHAN, "a new one")
    got = alone.go()
    assert got.people == [BOSS, ROHAN] and got.days == _days_since_the_full_run()
    assert _row(alone, ROHAN)["notes"] == "" and alone.signed_in() == [BOSS, ROHAN] and alone.go().days == 2


@pytest.mark.parametrize("answer", [RefreshError("internal_failure", retryable=True), OSError("no network")], ids=["busy", "no network"])
def test_no_sign_in_is_given_up_on_a_guess(alone, answer):
    alone.go()
    alone.google[ROHAN] = answer
    assert alone.go().people == [BOSS, ROHAN] and alone.signed_in() == [BOSS, ROHAN]


def test_a_sign_in_given_again_at_that_moment_is_not_set_aside(alone, monkeypatch):
    def refresh(self, request):
        if self.refresh_token == ROHAN:
            alone.sign_in(ROHAN, "a new one")
            raise ENDED
    monkeypatch.setattr("google.oauth2.credentials.Credentials.refresh", refresh)
    assert alone.go().people == [BOSS] and alone.signed_in() == [BOSS, ROHAN]
    assert alone.go().people == [BOSS, ROHAN]


def test_who_never_signed_in_is_taken_in_once_they_do(alone):
    with alone.db.write() as c:
        c.execute("INSERT INTO identity_map(source_email, target_email) VALUES (?, 'nina@new.x.example')", (NINA,))
    got = alone.go(delta=False, only=[NINA])
    assert got.people == got.accounts == [] and _said() == []                     # nothing to read them with: no account either
    assert _row(alone, NINA)["notes"] == f"{NINA} has not signed in yet"
    alone.sign_in(NINA)
    got = alone.go()
    assert got.people == got.accounts == [BOSS, NINA, ROHAN]


def test_whose_sign_in_only_brought_a_shared_drive_has_lost_no_account(alone):
    """Somebody signs in after the start and the next catch-up migrates the shared drive only they are in: it stands under their
    name before they have an account, and that read as an account deleted since (lesson 303)."""
    alone.sign_in(NINA)
    for what, to, kind, lies_in in (("d", "D", "shared_drive", None), ("f", "F", "folder", "D"), ("x", "X", "file", "F"),
                                    ("x::1", "C", "comment", None)):
        alone.db.record_mapping(NINA, what, to, kind, parent_target_id=lies_in)
    with alone.db.write() as c:
        c.execute("INSERT INTO identity_map(source_email, target_email) VALUES (?, 'nina@new.x.example')", (NINA,))
    got = alone.go(delta=False, only=[NINA])
    assert got.people == got.accounts == [NINA] and _said() == [] and _row(alone, NINA)["entity_type"] == "user"
    alone.db.record_mapping(NINA, "own", "OWN", "file", parent_target_id="nina's My Drive")
    assert alone.go().people == [BOSS, ROHAN] and "nina@new.x.example was deleted" in _said()[0][2]      # now it did go


def test_without_an_administrator_an_account_deleted_in_the_new_workspace_is_not_made_again(alone):
    """Nothing was looked at on this route, so every catch-up would have made it again, empty and with a licence."""
    alone.go()
    del alone.day.new.all[alone.day.new.find(NEW_ROHAN)[0]]
    got = alone.go()
    assert got.people == got.accounts == [BOSS]
    (status, times, said), = _said()
    assert status == "open" and said.startswith(f"{NEW_ROHAN} was deleted in the new Workspace.")
    alone.google[ROHAN] = ENDED                                 # and their sign-in ends as well
    alone.go()
    assert _row(alone, ROHAN)["notes"] == f"{AGAIN} and {NEW_ROHAN} was deleted in the new Workspace"
    assert [s[:2] for s in _said()] == [("open", 1)]                              # nothing new about the account


def test_without_an_administrator_another_address_in_the_old_workspace_is_followed(alone):
    """Each renewal of a sign-in names its account as it is called now (lesson 283): until then the next colleague who got the
    address would have been taken for them."""
    now = "r.sharma@x.example"
    alone.go()
    alone.called[ROHAN] = now
    assert alone.go(only=[ROHAN]).people == [now] and alone.go().people == [BOSS, now] and _said() == []
    assert _row(alone, now)["target_email"] == NEW_ROHAN and alone.signed_in() == [BOSS, now]
    assert alone.db.mapped_ids(now, ("file",)) == {f"f-{ROHAN}": f"t-{ROHAN}"}
    assert oauth_store.load_user(alone.st.user_token_dir, now)["account"] == now      # or nothing could be read with it
    alone.called[ROHAN] = "rohan@moved.example"                                       # another domain: domain_rename's to follow
    assert alone.go().people == [BOSS, now] and alone.signed_in() == [BOSS, now]
    assert alone.db.resolve_identity("rohan@moved.example") == NEW_ROHAN


def test_everyone_signed_out_at_once_is_left_out_until_they_are_back(alone):
    """An app removed or blocked: the check before a run stops it (readiness), unless somebody signed in whom nobody took in yet.
    Then everyone was tried at every catch-up, without a sign-in, and failed (lesson 304)."""
    alone.go()
    alone.google.update(dict.fromkeys((BOSS, ROHAN), ENDED))
    got = alone.go()
    assert got.people == got.accounts == [] and alone.signed_in() == [] and _said() == []
    alone.google.clear()
    assert alone.go().people == [BOSS, ROHAN]


@pytest.mark.parametrize("others", ["switched off in the old Workspace", "there are none", "the old Workspace ended"])
def test_a_deleted_new_account_is_not_made_again_when_nobody_else_is_left_either(run, others):
    """Two people, both out of reach at the same time: that was "everybody at once", so nobody was left out, and the deleted
    account was made again, empty and with a licence, where the real one could have come back (lesson 304)."""
    run.go()
    key, theirs = run.day.new.find(NEW_ROHAN)
    del run.day.new.all[key]
    if others == "there are none":
        with run.db.write() as c:
            c.execute("DELETE FROM identity_map WHERE source_email=?", (BOSS,))
    else:
        run.day.old.off |= {BOSS, ROHAN} if others == "the old Workspace ended" else {BOSS}
    tried = [BOSS] if others == "the old Workspace ended" else []      # and failed, so a person hears of it
    for delta in (True, False):
        got = run.go(delta=delta)
        assert got.people in (tried, []) and got.accounts == tried and _row(run, ROHAN)["entity_type"] == "left"
    run.day.new.all[key] = theirs
    run.day.old.off.clear()
    assert run.go().people == ([ROHAN] if others == "there are none" else [BOSS, ROHAN])
