"""An account of the OLD Workspace that has no Drive, no mailbox, no calendar or no to-do lists: no licence there, switched off for
that person, or the Workspace is no longer paid for; from the start, or from the middle of a run (lessons 315, 316, 325). It is
neither a failure nor a licence missing in the new Workspace, and holds nobody up. The whole route without an administrator is
played in tests/test_adminless_rehearsal.py; here are the single rules, and the route with an administrator."""
import contextlib
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import control_plane_db as cpdb
import cutover
import dms_handoff
import main
import migration_acceptance
import parity_gate
import pass_retry
import people_left
import readiness
import repair
import user_profiles
import user_signin
import verify_sample
import verify_scopes
from config import NO_SERVICE
from db import bulk_seed_identities, let_go, not_there
from mail_completion import compare_mail_counts
from tests.conftest import SRC_USER, TGT_USER
from tests.fakes import NO_SUCH, http_error
from verification_reads import until_gone

NO_DRIVE = 'exhausted 6 retries on HTTP 401 (authError): "Active session is invalid. Error code: 4"'
ANN, BEN = "ann@tenanta.com", "ben@tenanta.com"


class Without:
    """Whatever this account is asked, Google answers that it does not have the service."""

    def __init__(self, service):
        self.service = service

    def __getattr__(self, _):
        return lambda *a, **k: self

    def execute(self, *a, **k):
        raise http_error(*NO_SUCH[self.service])


def _lacks(db, who, *services):
    for s in services:
        db.log_audit(who, who, s, NO_SERVICE, "")


def _run(auth, db, settings, delta=False):
    return main.migrate_user(auth, db, settings, SRC_USER, TGT_USER, {"drive", "gmail", "calendar", "contacts", "tasks"}, delta, 1)


@pytest.mark.parametrize("split", [True, False])
@pytest.mark.parametrize("service", ["drive", "gmail", "calendar", "tasks"])
def test_everything_else_is_migrated_and_it_comes_once_the_account_has_it(auth, db, settings, identity, service, split):
    settings.mail_only_with_links, settings.max_retries = split, 0
    settings.migrate_contacts = settings.migrate_tasks = True
    auth.source_drive(SRC_USER).add_binary("Plan.pdf", data=b"plan")
    auth.source_gmail(SRC_USER).add_message(b"Message-ID: <a@x>\r\nSubject: a\r\n\r\nhi", ["INBOX"])
    auth.source_calendar(SRC_USER).add_event("Review")
    auth.source_people(SRC_USER).add_contact("Cara")
    todo = auth.source_tasks(SRC_USER)
    todo.add_task(todo.add_list("Work"), "Call the bank")
    key, there = ("source", service, SRC_USER), {"drive": "file", "gmail": "message", "calendar": "event", "tasks": "task"}
    has, auth._svcs[key] = auth._svcs[key], Without(service)
    through = ("DONE", "AWAITING_DMS") if split else ("DONE",)

    for delta in (False, True):
        out = _run(auth, db, settings, delta)
        assert out["status"] in through and set(out["no_access"]) == {service}, out
        assert not_there(db.conn) == {(SRC_USER, service): False}
        assert not db.conn.execute("SELECT item_type, error_message FROM audit_log WHERE status LIKE 'FAILED%'").fetchall()
    came = {k for (k,) in db.conn.execute("SELECT DISTINCT type FROM id_mapping")}
    assert {"contact", *(there.values() if not split else ())} - {there[service]} <= came and there[service] not in came

    auth._svcs[key] = has
    out = _run(auth, db, settings, True)
    assert out["status"] in through and not out.get("no_access") and not_there(db.conn) == {}, out
    if split and service == "gmail":      # no link in it: Google's import brings it, which has had nothing to read until now
        assert db.conn.execute("SELECT 1 FROM audit_log WHERE item_type='message' AND status<>'SUCCESS'").fetchone()
    else:
        assert db.conn.execute("SELECT 1 FROM id_mapping WHERE type=?", (there[service],)).fetchone()


@pytest.mark.parametrize("light, stops", [(NO_DRIVE, True), ("", False), ("HTTP 503 backendError", False)])
def test_nothing_more_is_asked_of_an_account_that_lost_it(light, stops):
    """Every item that was left took a minute of tries of its own. A hiccup is no loss: the one light question after it is answered,
    or not answered at all."""
    asked = []

    def drive(who):
        def execute():
            asked.append("light")
            if light:
                raise RuntimeError(light)
        return SimpleNamespace(about=lambda: SimpleNamespace(get=lambda fields: SimpleNamespace(execute=execute)))
    engine = SimpleNamespace(gone="", source_user=ANN, auth=SimpleNamespace(source_drive=drive))
    for _ in range(3):
        with pytest.raises(RuntimeError, match="Active session"), until_gone(engine, "drive"):
            asked.append("item")
            raise RuntimeError(NO_DRIVE)
    assert asked == ["item", "light"] * (1 if stops else 3)


def test_what_was_never_reached_is_no_failure_and_what_was_refused_waits(db):
    db.record_mapping(ANN, "f1", "t1", "file")
    for item, kind, why in (("f1", "file", NO_DRIVE), ("f2", "file", NO_DRIVE), ("f3", "file", "HTTP 403 cannotCopyFile"),
                            ("f1::c1", "comment", NO_DRIVE)):
        db.log_audit(ANN, item, kind, "FAILED", why)
    _lacks(db, ANN, "drive")
    _lacks(db, BEN, "calendar")
    assert not_there(db.conn) == {(ANN, "drive"): True, (BEN, "calendar"): False}
    assert not_there(db.conn, BEN) == {(BEN, "calendar"): False}
    let_go(db, ANN, "drive")
    left = {r[0] for r in db.conn.execute("SELECT item_id FROM audit_log WHERE status='FAILED'")}
    assert left == {"f1", "f3", "f1::c1"}      # f2 has no copy: it was not reached
    # What is left takes no round of retries while there is no Drive, and is asked for again once there is one.
    assert [u for u, _ in pass_retry.failures(db, [ANN], {"drive"})["transient"]] == []
    assert repair.retry_unreadable_reads(None, db, None)["candidates"] == 0
    db.log_audit(ANN, ANN, "drive", "SUCCESS", None)
    assert repair.retry_unreadable_reads(None, db, None)["candidates"] == 1


def test_a_second_look_that_fails_finds_nothing_removed(auth, db, settings, identity, monkeypatch):
    """One listing that Google failed after the first run named every item of that service "Source changed during migration"."""
    looks = iter([({("drive", "file", "f1"): "1", ("gmail", "message", "m1"): "1"}, {}), ({("gmail", "message", "m1"): "2"}, {"drive": "503"})])
    monkeypatch.setattr(migration_acceptance, "inventory", lambda *a: next(looks))
    monkeypatch.setattr("verify_sample.run", lambda auth, db, st, who, services, **k: {"users": {SRC_USER: {}}})
    got = migration_acceptance.Acceptance(auth, db, settings, SRC_USER, TGT_USER, {"drive", "gmail"}).finish(repair=False)
    assert [(c["service"], c["change"]) for c in got["sourceChanges"]] == [("gmail", "modified")]
    assert got["inventoryErrors"] == {"drive": "503"} and not got["complete"]


def test_a_first_runs_second_look_leaves_out_what_is_gone(auth, db, settings, identity, monkeypatch):
    settings.source_auth = "user"
    monkeypatch.setattr(migration_acceptance, "inventory", lambda *a: ({("drive", "file", "f1"): "1", ("gmail", "message", "m1"): "1"}, {}))
    a = migration_acceptance.Acceptance(auth, db, settings, SRC_USER, TGT_USER, {"drive", "gmail"})
    assert a.without({"drive": "gone"}) is a and a.services == ("gmail",) and set(a.before) == {("gmail", "message", "m1")}
    assert a.without({"gmail": "gone"}) is None


def test_googles_import_waits_for_nobody_without_a_mailbox(db):
    """One such person was held back at every catch-up: the import ended with 2 and no check followed, for anybody."""
    bulk_seed_identities(db, [(ANN, "ann@tenantb.com"), (BEN, "ben@tenantb.com")])
    _lacks(db, ANN, "gmail")
    db.set_identity_status(ANN, "BLOCKED", "")

    def box(who):
        assert who == BEN, "whose mailbox is not there is not read"
        page = Mock()
        page.users.return_value.messages.return_value.list.return_value.execute.return_value = {}
        return page
    with sqlite3.connect(db.path) as conn:
        held, notes = dms_handoff.assess(conn, box)
        assert held == {} and set(dms_handoff.nothing_owed(conn, notes)) == {ANN, BEN} and set(dms_handoff.no_mailbox(conn)) == {ANN}


def test_nobodys_emails_are_counted_where_there_is_no_mailbox(auth, db, settings):
    bulk_seed_identities(db, [(ANN, "ann@tenantb.com"), (BEN, "ben@tenantb.com")])
    _lacks(db, ANN, "gmail")
    got = compare_mail_counts(auth, db, settings, progress=lambda _: None)
    assert [u["source"] for u in got["users"]] == [BEN] and not got["blocked"]
    _lacks(db, BEN, "gmail")
    assert compare_mail_counts(auth, db, settings, progress=lambda _: None)["users"] == []      # an end, not "nobody to count"


def test_the_switch_list_asks_nobody_without_a_mailbox_about_their_signature(db, settings, monkeypatch):
    bulk_seed_identities(db, [(ANN, "ann@tenantb.com"), (BEN, "ben@tenantb.com")])
    _lacks(db, ANN, "gmail", "drive")
    asked = {}
    for name in ("signatures", "first_passwords"):
        monkeypatch.setattr(cutover, name, lambda auth, pairs, name=name: asked.setdefault(name, [s for s, _ in pairs]) and {"rows": []})
    monkeypatch.setattr(cutover, "view", lambda aid: {"items": [1]})
    monkeypatch.setattr(cutover, "switch", lambda aid: None)
    monkeypatch.setattr(cutover, "_config", lambda aid: {"db_path": db.path, "source": "tenanta.com", "domain": "tenantb.com"})
    monkeypatch.setattr(cutover, "_alone", lambda aid: (False, False))
    monkeypatch.setattr(cutover, "_before_path", lambda aid: Mock())
    for name in ("dns", "by_hand", "apps_before"):
        monkeypatch.setattr(cutover, name, lambda *a: None)
    monkeypatch.setattr("switch_addresses.note", lambda *a, **k: None)
    settings.migrate_groups = False
    cutover.check(9499, settings=settings, auth=Mock(), events=lambda side: None)
    assert asked == {"signatures": [BEN], "first_passwords": [ANN, BEN]}      # they get a first password all the same


@pytest.mark.parametrize("listed, called", [({ANN: "Ann Marie Shah"}, ("Ann Marie", "Shah")), ({}, ("Ann", "User"))])
def test_who_has_no_drive_there_is_still_called_by_name(monkeypatch, listed, called):
    monkeypatch.setattr(user_signin, "colleagues", lambda settings, auth: listed)
    auth = SimpleNamespace(settings=None, source_drive=lambda who: Without("drive"))
    first = user_profiles._own_names(auth, ANN)[0]
    assert (first["givenName"], first["familyName"]) == called


def test_before_the_start_the_page_says_what_nobody_has_there():
    class Google:
        def api(self, tenant, name, who):
            return Without("drive") if name == "drive" or (name == "gmail" and who == ANN) else Mock()
    got = {r["name"].removeprefix("service: "): r for r in readiness.app_services(None, [ANN, BEN], Google())}
    assert got["Drive"]["ok"] is None and got["Drive"]["none"] and "no Drive for any of the 2 people who were asked" in got["Drive"]["detail"]
    assert got["Gmail"]["ok"] is True and "none" not in got["Gmail"]      # Ben has a mailbox


def test_the_verdict_waits_for_no_check_of_what_was_never_there(db):
    """And for what was migrated before it went away the last check stands: asking again what is gone makes none of it old."""
    bulk_seed_identities(db, [(ANN, "ann@tenantb.com")])

    def checked(*services):
        db.conn.execute("DELETE FROM user_verification")
        db.conn.executemany("INSERT INTO user_verification(source_user,service,verified_at,verdict,payload) VALUES(?,?,'2026-12-01T00:00:00Z',"
                            "'IDENTICAL','{}')", [(ANN, s) for s in services])
        db.conn.commit()
        return parity_gate.assess(db.conn)
    rest = [s for s in parity_gate.SERVICES if s != "drive"]
    assert [u["service"] for u in checked(*rest)["unverified"]] == ["drive"]
    _lacks(db, ANN, "drive")
    assert checked(*rest)["verdict"] == "PARITY"
    db.conn.execute("INSERT INTO id_mapping(source_user,source_id,target_id,type) VALUES(?,'f1','t1','file')", (ANN,))
    db.log_audit(ANN, "f1", "file", "SUCCESS", "")      # brought by the last run before it went, after the last check
    assert checked(*rest)["verdict"] == "UNVERIFIED" and checked("drive", *rest)["verdict"] == "PARITY"


# -- a company with an administrator whose old Workspace ends bit by bit (lesson 325) --------------------------------------
ALL = ("drive", "gmail", "calendar", "contacts", "tasks")
PEOPLE = {SRC_USER: TGT_USER, BEN: "ben@tenantb.com"}      # alice@ is the administrator


@pytest.fixture
def ending(auth, db, settings, tmp_path, monkeypatch, caplog):
    """Catch-ups as main runs them, with everything it asks Google before it starts, and the check after each."""
    import googleapiclient.discovery as disc
    cp = str(tmp_path / "cp.db")
    monkeypatch.setattr(cpdb, "_db_path", lambda: cp)
    cpdb.apply_migrations(cp)
    with cpdb.rw() as c:
        c.execute("INSERT INTO accounts (id, email, password_hash, name) VALUES (13, 'a@x', 'h', 'A')")
    (tmp_path / "k.json").write_text('{"project_id": "p", "client_id": "c"}')
    settings.source_sa_key = settings.target_sa_key = str(tmp_path / "k.json")
    settings.account_id, settings.source_admin, settings.target_admin, settings.max_retries = 13, SRC_USER, TGT_USER, 0
    settings.migrate_contacts = settings.migrate_tasks = settings.source_read_only = True
    bulk_seed_identities(db, list(PEOPLE.items()))
    auth.source_drive(BEN, writable=True)._ids = auth.source_drive(SRC_USER, writable=True)._ids      # no two files with one id

    def service(name, who):
        side = "source" if who.endswith("@tenanta.com") else "target"
        if name == "admin":
            return Mock(**{"users.return_value.list.return_value.execute.return_value": {
                "users": [{"primaryEmail": w} for w in (PEOPLE if side == "source" else PEOPLE.values())]}})
        return getattr(auth, f"{side}_{name}")(who)
    auth.api = lambda side, name, who: service(name, who)
    scopes = [readiness.G + f"{x}.readonly" for x in ("admin.directory.user", "drive", "gmail", "calendar", "contacts", "tasks")]
    for where, name, stand_in in (
            (disc, "build", lambda api, version, credentials, cache_discovery: service(api, credentials)),
            (readiness, "_creds", lambda key, scopes, who: who), (readiness, "_own_project", lambda *a: readiness._row("own project", True)),
            (verify_scopes, "probe_scope", lambda key, who, scope: (scope in scopes, "not delegated")),
            (verify_scopes, "migrate_source_scopes", lambda s: scopes), (verify_scopes, "required_scopes", lambda s, side: scopes),
            (people_left, "look", lambda auth, db, settings, only, *a: (0, only)), (main.memtrace, "start", lambda: None),
            (main, "_registered", lambda *a: contextlib.nullcontext()), (main, "_gate_on_delegation", lambda s: None),
            (main, "_memory_watchdog", lambda *a, **k: None), (main, "_metrics_flusher", lambda *a, **k: None),
            (main, "_heartbeat", lambda *a: None), (main, "_groups_due", lambda db: False)):
        monkeypatch.setattr(where, name, stand_in)
    monkeypatch.setenv("BITPORT_READINESS_GATE", "1")
    held = {}

    def gone(*services):
        for s in services:
            for who in PEOPLE:
                key = ("source", s, who)
                held[key], auth._svcs[key] = auth._get(*key), Without(s)

    def back():
        auth._svcs.update(held)
        held.clear()

    def write(n):
        """One thing of each kind, in whatever everybody still has."""
        for who in PEOPLE:
            for s in ALL:
                svc = auth._get("source", s if s != "contacts" else "people", who)
                if isinstance(svc, Without):
                    continue
                if s == "drive":
                    svc.add_binary(f"{n}.pdf", data=n.encode())
                elif s == "gmail":
                    svc.add_message(f"Message-ID: <{n}@x>\r\nSubject: {n}\r\n\r\nhi".encode(), ["INBOX"])
                elif s == "calendar":
                    svc.add_event(n)
                elif s == "contacts":
                    svc.add_contact(n)
                else:
                    svc.add_task(next(iter(svc.task_store), None) or svc.add_list("Work"), n)

    def go(*goes):
        """What came, and what Bitport says to whoever runs the migration. `goes`: what ends between the run and its check."""
        was = db.conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM id_mapping").fetchone()[0]
        caplog.clear()
        main._run_with_memory_pause(auth, db, settings, set(ALL), delta=True, delta_days=2)
        gone(*goes)
        verify_sample.run_and_save(auth, db, settings, base=str(tmp_path))
        with cpdb.ro() as c:
            said = [r["title"] for r in c.execute("SELECT title FROM incidents WHERE status='open'")]
        came = [r[0] for r in db.conn.execute("SELECT type FROM id_mapping WHERE rowid>? AND type NOT IN ('task_list', 'thread')", (was,))]
        assert {r["status"] for r in db.all_identities()} == {"DONE"}
        assert {r[0] for r in db.conn.execute("SELECT verdict FROM user_verification")} == {"IDENTICAL"}
        gate = parity_gate.assess(db.conn)
        assert gate["verdict"] == "PARITY", (gate["unverified"], gate["differences"])
        assert not [r.getMessage() for r in caplog.records if r.levelname in ("WARNING", "ERROR")]      # nothing a later day calls "keeps coming back"
        return sorted(came), said
    return SimpleNamespace(gone=gone, back=back, write=write, go=go, db=db)


def test_what_it_still_gives_out_goes_on_being_migrated(ending):
    """infinexcreation.com, 2 Jan 2027: the calendar and the to-dos went first, the email an hour and a half later, the files never.
    Every catch-up of these hours was refused, because the administrator had no calendar; the emails of that time never came."""
    k, both = ending, lambda *kinds: sorted([*kinds, *kinds])      # noqa: E731
    k.write("before")
    assert k.go() == (both("contact", "event", "file", "message", "task"), [])
    k.gone("calendar", "tasks")
    for who in PEOPLE:      # as the version before this one left them
        k.db.log_audit(who, who, "calendar", "FAILED", "HTTP 403 (notACalendarUser)")
        k.db.set_identity_status(who, "FAILED", "calendar: HTTP 403")
    k.write("between")
    assert k.go("gmail") == (both("contact", "file", "message"), ["Nobody has their calendar and tasks in the old Workspace any more"])
    k.write("after")
    assert k.go() == (both("contact", "file"), ["Nobody has their email, calendar and tasks in the old Workspace any more"])
    k.gone("drive")
    for _ in range(2):
        assert k.go() == ([], ["Nobody has their Drive, email, calendar and tasks in the old Workspace any more"])
    k.back()
    k.write("again")
    assert k.go() == (both("contact", "event", "file", "message", "task"), [])
