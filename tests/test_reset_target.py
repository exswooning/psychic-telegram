"""
tests/test_reset_target.py
==========================
Emptying the target tenant so a reconciliation means something.

phases.py treats target >= source as a pass — right for detecting loss, blind
to a target that was not empty. Observed live: a target holding 2,470 files
from earlier experiments produced "OK drive files 3,813" against a source of
1,342. The migration was in fact correct, but that verdict verified nothing.

This tool deletes from a live tenant, so the tests are about its guards.
"""

from __future__ import annotations

import inspect

import pytest

import reset_target
from config import Settings


def settings(src="c.example.com", tgt="a.example.com"):
    s = Settings()
    s.source_domain, s.target_domain = src, tgt
    return s


class TestGuards:
    def test_sandbox_mode_is_required(self, monkeypatch):
        monkeypatch.delenv("SANDBOX_MODE", raising=False)
        with pytest.raises(SystemExit, match="SANDBOX_MODE"):
            reset_target.assert_sandbox(settings(), "a.example.com")

    def test_the_typed_domain_must_match_the_target(self, monkeypatch):
        monkeypatch.setenv("SANDBOX_MODE", "true")
        with pytest.raises(SystemExit, match="does not match"):
            reset_target.assert_sandbox(settings(), "something-else.com")

    def test_typing_the_source_domain_does_not_authorise_a_target_wipe(self, monkeypatch):
        """The likeliest slip, and the most expensive: emptying the source
        would destroy the corpus the migration is supposed to move."""
        monkeypatch.setenv("SANDBOX_MODE", "true")
        with pytest.raises(SystemExit):
            reset_target.assert_sandbox(settings(), "c.example.com")

    def test_a_protected_domain_is_refused(self, monkeypatch):
        monkeypatch.setenv("SANDBOX_MODE", "true")
        monkeypatch.setenv("PROTECTED_DOMAINS", "a.example.com,corp.com")
        with pytest.raises(SystemExit, match="PROTECTED_DOMAINS"):
            reset_target.assert_sandbox(settings(), "a.example.com")

    def test_identical_source_and_target_is_refused(self, monkeypatch):
        """Nothing good can come of it, and the domain check alone would pass."""
        monkeypatch.setenv("SANDBOX_MODE", "true")
        monkeypatch.delenv("PROTECTED_DOMAINS", raising=False)
        # Refused either way: the permanent source guard now speaks first.
        with pytest.raises(SystemExit, match="same|source domain"):
            reset_target.assert_sandbox(settings("x.com", "x.com"), "x.com")

    def test_a_correct_invocation_passes(self, monkeypatch):
        monkeypatch.setenv("SANDBOX_MODE", "true")
        monkeypatch.delenv("PROTECTED_DOMAINS", raising=False)
        reset_target.assert_sandbox(settings(), "a.example.com")


class TestItReusesTheSeedersReset:
    def test_it_calls_the_seeder_reset_functions(self):
        """Not a second implementation: the seeder's reset is already guarded,
        tested, and scoped to the MIGRATION-TEST roots."""
        src = inspect.getsource(reset_target.reset_one)
        for fn in ("reset_drive", "reset_gmail", "reset_calendar", "reset_chat"):
            assert f"seed.{fn}" in src

    def test_it_uses_target_credentials_throughout(self):
        """Passing source clients here would empty the wrong tenant."""
        src = inspect.getsource(reset_target.reset_one)
        assert "auth.target_drive" in src
        assert "auth.target_gmail" in src
        assert "auth.target_calendar" in src
        assert "source_drive" not in src and "source_gmail" not in src

    def test_one_failing_service_does_not_abort_the_rest(self):
        src = inspect.getsource(reset_target.reset_one)
        assert src.count("except Exception") >= 2


class TestSelectiveServiceReset:
    """
    Before --services existed, reset_target.py always wiped all four
    services together. That is wrong the moment only one of them needs a
    redo -- e.g. comparing Drive transfer modes after Gmail/Calendar/Chat
    already migrated successfully. Wiping everything to retest Drive would
    have destroyed real, already-correct data for no reason.
    """

    def test_default_resets_every_service(self, monkeypatch):
        calls = []
        monkeypatch.setattr(reset_target, "_load_seeder", lambda: _fake_seeder(calls))
        out = reset_target.reset_one(settings(), _FakeAuth(), "a@a.example.com")
        assert calls == ["drive", "gmail", "calendar", "contacts", "tasks", "chat"]
        assert out["drive"] == out["gmail"] == out["calendar"] == out["chat"] == 1
        assert out["contacts"] == out["tasks"] == 1      # a rerun must not double them

    def test_services_drive_only_touches_nothing_else(self, monkeypatch):
        calls = []
        monkeypatch.setattr(reset_target, "_load_seeder", lambda: _fake_seeder(calls))
        out = reset_target.reset_one(settings(), _FakeAuth(), "a@a.example.com",
                                     services=("drive",))
        assert calls == ["drive"]
        assert out["drive"] == 1
        assert out["gmail"] == out["calendar"] == out["chat"] == out["contacts"] == out["tasks"] == 0

    def test_unknown_service_name_is_refused_at_the_cli(self):
        with pytest.raises(SystemExit, match="unknown service"):
            reset_target.main(["--confirm-domain", "a.example.com",
                              "--services", "drive,carrier-pigeon"])

    def test_services_argument_defaults_to_every_service(self):
        """The flag exists to narrow scope, not to require it on every call
        -- an operator who never heard of --services must get today's
        full-wipe behavior unchanged."""
        assert reset_target.ALL_SERVICES == ("drive", "gmail", "calendar", "chat", "contacts", "tasks")


class _FakeGmail:
    """Just enough of the Gmail client: a paged listing that remembers the query, and trash()."""
    def __init__(self, pages):
        self.pages, self.queries, self.trashed = list(pages), [], []

    def users(self):
        return self

    def messages(self):
        return self

    def list(self, userId, q, maxResults, pageToken=None):
        self.queries.append(q)
        page = self.pages[0 if pageToken is None else int(pageToken)]
        return _Call({"messages": [{"id": i} for i in page],
                      **({"nextPageToken": str(self.pages.index(page) + 1)} if page is not self.pages[-1] else {})})

    def trash(self, userId, id):
        self.trashed.append(id)
        return _Call({})


class _Call:
    def __init__(self, value):
        self.value = value

    def execute(self):
        return self.value


class TestGoogleWelcomeMail:
    """A reset-and-rerun cycle left a pair of Google's welcome mail on the target each time: the
    seeder's reset only trashes @seed.test mail, and the source's welcome mail is copied across."""

    def test_it_trashes_every_page_of_googles_own_mail_and_counts_it(self):
        g = _FakeGmail([["a", "b"], ["c"]])
        assert reset_target.trash_google_welcome_mail(g) == 3
        assert g.trashed == ["a", "b", "c"]

    def test_it_only_asks_for_mail_from_google_and_never_lists_the_trash(self):
        g = _FakeGmail([[]])
        assert reset_target.trash_google_welcome_mail(g) == 0
        assert g.queries == ["from:mail-noreply@google.com"]      # no `in:anywhere`: the trash is left as it is

    def test_the_reset_does_it_for_mail_and_only_for_mail(self, monkeypatch):
        calls, swept = [], []
        monkeypatch.setattr(reset_target, "_load_seeder", lambda: _fake_seeder(calls))
        monkeypatch.setattr(reset_target, "trash_google_welcome_mail", lambda g: swept.append(g) or 4)
        out = reset_target.reset_one(settings(), _FakeAuth(), "a@a.example.com")
        assert swept == [("gmail", "a@a.example.com")] and out["gmail"] == 1 + 4
        swept.clear()
        reset_target.reset_one(settings(), _FakeAuth(), "a@a.example.com", services=("drive",))
        assert swept == []

    def test_a_mailbox_the_reset_could_not_reach_is_not_swept_or_reported_twice(self, monkeypatch, capsys):
        class Seed:
            def reset_drive(self, svc, st): return 0
            def reset_gmail(self, svc, st): raise RuntimeError("invalid_grant")
            def reset_calendar(self, svc, st): return 0
            def reset_chat(self, svc, st, local): return 0
            def reset_contacts(self, svc, st): return 0
            def reset_tasks(self, svc, st): return 0
        swept = []
        monkeypatch.setattr(reset_target, "_load_seeder", lambda: Seed())
        monkeypatch.setattr(reset_target, "trash_google_welcome_mail", lambda g: swept.append(g) or 1)
        reset_target.reset_one(settings(), _FakeAuth(), "ghost@a.example.com")
        assert swept == [] and capsys.readouterr().out.count("invalid_grant") == 1

    def test_a_failure_tidying_up_does_not_lose_the_rest_of_the_reset(self, monkeypatch):
        calls = []
        monkeypatch.setattr(reset_target, "_load_seeder", lambda: _fake_seeder(calls))
        monkeypatch.setattr(reset_target, "trash_google_welcome_mail", lambda g: 1 / 0)
        out = reset_target.reset_one(settings(), _FakeAuth(), "a@a.example.com")
        assert calls == ["drive", "gmail", "calendar", "contacts", "tasks", "chat"] and out["chat"] == 1


class _FakeAuth:
    def target_drive(self, user):
        return ("drive", user)

    def target_gmail(self, user):
        return ("gmail", user)

    def target_calendar(self, user):
        return ("calendar", user)

    def target_chat(self, user):
        return ("chat", user)

    def target_people(self, user):
        return ("people", user)

    def target_tasks(self, user):
        return ("tasks", user)


def _fake_seeder(calls: list):
    class _Seed:
        def reset_drive(self, svc, settings):
            calls.append("drive")
            return 1

        def reset_gmail(self, svc, settings):
            calls.append("gmail")
            return 1

        def reset_calendar(self, svc, settings):
            calls.append("calendar")
            return 1

        def reset_chat(self, svc, settings, local):
            calls.append("chat")
            return 1

        def reset_contacts(self, svc, settings):
            calls.append("contacts")
            return 1

        def reset_tasks(self, svc, settings):
            calls.append("tasks")
            return 1
    return _Seed()


class TestItDoesNotShadowTheRealVerify:
    """
    data-generator/ holds its own verify.py. Putting that directory on
    sys.path -- as this module first did, to import the seeder -- shadowed the
    real one for the rest of the process, and the shadowed copy has none of
    the cutover-gate guards.

    Caught by the suite rather than in isolation: these tests passed alone and
    failed together, because merely importing reset_target made
    `verify.UserReport([]).ok` return True again. That is the exact false-pass
    those guards exist to prevent, reintroduced by an import side effect.
    """

    def test_importing_this_module_leaves_verify_intact(self):
        import verify

        assert verify.UserReport(source="a", target="b").ok is False

    def test_the_real_verify_is_the_one_loaded(self):
        import os

        import verify

        assert os.path.basename(os.path.dirname(verify.__file__)) != "data-generator"

    def test_reset_target_itself_adds_nothing_to_the_path(self):
        """pytest puts data-generator on sys.path itself when it collects the
        tests living there, so the suite-wide state is not this module's to
        assert. What is this module's business is not adding it."""
        import sys

        # seed_sandbox inserts the repo root itself at module level, which is
        # a harmless duplicate. The entry that must not survive is
        # data-generator, because that is the one which shadows verify.py.
        gen = [p for p in sys.path if p.endswith("data-generator")]
        reset_target._load_seeder()
        after = [p for p in sys.path if p.endswith("data-generator")]
        assert after == gen, "the seeder loader left data-generator on sys.path"

    def test_the_seeder_is_loaded_by_file_path(self):
        """Appending rather than prepending would still shadow later imports;
        loading by path shadows nothing."""
        from seed_loader import load_seed_sandbox

        src = inspect.getsource(load_seed_sandbox)
        assert "spec_from_file_location" in src
        assert "sys.path.remove" in src


def test_a_service_it_could_not_reach_fails_the_reset(monkeypatch, capsys):
    """'Removed: 0' with rc 0 read as a clean reset while every token was refused."""
    import reset_target as R

    monkeypatch.setattr(R, "reset_one", lambda s, a, u, svc: {
        "user": u, "drive": 0, "gmail": 0, "calendar": 0, "chat": 0, "unreachable": ["drive"]})
    monkeypatch.setattr(R, "assert_sandbox", lambda *a, **k: None)

    class DB:
        def __init__(self, p): pass
        def all_identities(self):
            return [{"entity_type": "user", "source_email": "a@s.com", "target_email": "a@t.com"}]
    monkeypatch.setattr(R, "MigrationDB", DB)
    monkeypatch.setattr(R, "AuthManager", lambda s: None)
    rc = R.main(["--confirm-domain", "x", "--yes", "--services", "drive"])
    assert rc == 1 and "NOT RESET" in capsys.readouterr().out


def test_a_wipe_counts_users_for_the_jobs_page(monkeypatch, capsys):
    """A 300-user wipe read Progress "--" and ETA "--" for its whole run: it
    printed a line per user with nothing to count against. "[n/total]" is the
    one thing the Jobs page turns into a percentage."""
    import webui
    monkeypatch.setattr(reset_target, "reset_one", lambda s, a, u, svc: {
        "user": u, "drive": 1, "gmail": 2, "calendar": 0, "chat": 0})
    st = type("S", (), {"target_domain": "t.com", "source_domain": "s.com"})()
    totals, unreached = reset_target.reset_all(
        st, None, ["a@t.com", "b@t.com", "c@t.com"], ("drive",), 2)
    lines = capsys.readouterr().out.splitlines()
    assert (totals["drive"], totals["gmail"], unreached) == (3, 6, [])
    assert webui._counter_progress_pct(lines[:1]) == 0
    assert webui._counter_progress_pct(lines[:2]) == 33.33
    assert webui._counter_progress_pct(lines) == 100



def test_chat_spaces_the_ledger_made_are_deleted_by_id(tmp_path):
    """A migrated DM or group chat has no name, so the name-based reset never matched
    it and every reset-and-rerun left another copy (three of seeduser200's, 2026-10-04)."""
    from db import MigrationDB
    path = str(tmp_path / "l.db")
    db = MigrationDB(path)
    with db.write() as conn:
        conn.execute("INSERT INTO identity_map(source_email, target_email, entity_type, status) "
                     "VALUES ('u@a.example.com', 'u@b.example.com', 'user', 'DONE')")
    db.record_mapping("u@a.example.com", "spaces/SRC1", "spaces/TGT1", "chat_space")
    db.record_mapping("u@a.example.com", "spaces/SRC2", "spaces/GONE", "chat_space")
    deleted = []

    class Chat:
        def spaces(self): return self
        def delete(self, name):
            class C:
                def execute(s):
                    if name == "spaces/GONE":
                        raise RuntimeError("HTTP 404 NOT_FOUND")
                    deleted.append(name)
            return C()
    st = settings(); st.db_path = path
    auth = type("A", (), {"target_chat": lambda self, u: Chat()})()
    assert reset_target._delete_ledger_spaces(st, auth, "u@b.example.com") == 1
    assert deleted == ["spaces/TGT1"]


def test_a_reset_with_no_services_leaves_chat_alone_unless_chat_is_on(monkeypatch):
    import reset_target as R
    monkeypatch.delenv("MIGRATE_CHAT", raising=False)
    assert "chat" not in R.default_services() and "drive" in R.default_services()
    monkeypatch.setenv("MIGRATE_CHAT", "true")
    assert "chat" in R.default_services()


@pytest.fixture(autouse=True)
def _no_purge_client(monkeypatch):
    """A laptop has the real target key on disk, which would build a client that deletes for good: never in a test."""
    import reset_target
    monkeypatch.setattr(reset_target, "_purge_client", lambda settings, user: None)


def test_the_mail_reset_is_given_a_purge_client_when_the_target_key_can_delete(monkeypatch):
    got = {}

    class Seed:
        def reset_drive(self, svc, st): return 0
        def reset_gmail(self, svc, st, _purge_client=None): got["purge"] = _purge_client; return 3
        def reset_calendar(self, svc, st): return 0
        def reset_chat(self, svc, st, local): return 0
        def reset_contacts(self, svc, st): return 0
        def reset_tasks(self, svc, st): return 0
    monkeypatch.setattr(reset_target, "_load_seeder", lambda: Seed())
    monkeypatch.setattr(reset_target, "trash_google_welcome_mail", lambda g: 0)
    monkeypatch.setattr(reset_target, "_purge_client", lambda settings, user: "PURGE")
    reset_target.reset_one(settings(), _FakeAuth(), "a@a.example.com", services=("gmail",))
    assert got["purge"] == "PURGE"


def test_the_reset_deletes_what_the_ledger_says_the_migration_wrote_outside_the_seeded_tree(tmp_path):
    """c03, P3.5 run 1b: fixture shortcuts at the My Drive root outlived every reset and were made again beside the old."""
    import sqlite3
    from types import SimpleNamespace
    db = tmp_path / "l.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE identity_map (source_email TEXT, target_email TEXT)")
    c.execute("CREATE TABLE id_mapping (source_user TEXT, source_id TEXT, target_id TEXT, type TEXT)")
    c.execute("INSERT INTO identity_map VALUES ('u@a.example.com', 'u@b.example.com')")
    c.executemany("INSERT INTO id_mapping VALUES (?,?,?,?)", [
        ("u@a.example.com", "s1", "t1", "shortcut"), ("u@a.example.com", "s2", "t2", "file"),
        ("u@a.example.com", "m1", "m1", "file"),                    # moved: one id on both sides, never deleted
        ("u@a.example.com", "s3", "t3", "message"), ("other@a.example.com", "s4", "t4", "file")])
    c.commit(); c.close()
    deleted = []

    class Files:
        def list(self, **_):         # what is at the root of the target My Drive: two mapped, one the user's own
            return SimpleNamespace(execute=lambda: {"files": [{"id": "t1"}, {"id": "t2"}, {"id": "theirs"},
                                                              {"id": "q1", "name": ".Quarantined duplicate 1bexmI0n - x.txt"}]})

        def delete(self, fileId, **_):
            deleted.append(fileId)
            return SimpleNamespace(execute=lambda: {})

    class Auth:
        def target_drive(self, user):
            return SimpleNamespace(files=lambda: Files())
    n = reset_target._delete_ledger_drive_items(SimpleNamespace(db_path=str(db)), Auth(), "u@b.example.com")
    assert n == 3 and sorted(deleted) == ["q1", "t1", "t2"]      # q1: repair's own copy (incident #268)


def test_the_shared_drives_the_ledger_maps_are_deleted_with_their_contents(tmp_path):
    import sqlite3
    from types import SimpleNamespace
    import reset_target
    path = tmp_path / "l.db"
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE id_mapping (source_user, source_id, target_id, type)")
    c.executemany("INSERT INTO id_mapping VALUES (?,?,?,?)", [
        ("a", "S1", "T1", "shared_drive"), ("b", "S1", "T1", "shared_drive"), ("a", "S2", "T2", "shared_drive"),
        ("a", "M1", "M1", "shared_drive"),          # a moved drive keeps its id: never deleted
        ("a", "F1", "TF", "file")])
    c.commit(); c.close()
    calls = []

    class Drives:
        def delete(self, **kw):
            calls.append(kw)
            if kw["driveId"] == "T2":
                return SimpleNamespace(execute=lambda: (_ for _ in ()).throw(RuntimeError("HttpError 404 notFound")))
            return SimpleNamespace(execute=lambda: {})

    auth = SimpleNamespace(target_drive=lambda who: SimpleNamespace(drives=lambda: Drives()))
    st = SimpleNamespace(db_path=str(path), target_admin="admin@b.test")
    assert reset_target._delete_ledger_shared_drives(st, auth) == 1
    assert sorted(k["driveId"] for k in calls) == ["T1", "T2"]
    assert all(k["useDomainAdminAccess"] and k["allowItemDeletion"] for k in calls)


def test_a_whole_tenant_ledger_reset_clears_the_shared_drive_records(tmp_path):
    import reset_drive_ledger
    from db import MigrationDB
    db = MigrationDB(str(tmp_path / "l.db"))
    db.record_mapping("admin@a", "SD1", "TD1", "shared_drive")
    db.record_mapping("admin@a", "MOVED", "MOVED", "shared_drive")      # a moved drive keeps its id: kept
    db.log_audit("admin@a", "SD1", "shared_drive_member", "FAILED", "404")
    assert reset_drive_ledger.clear_shared_drive_records(db) == 2
    left = db.conn.execute("SELECT source_id FROM id_mapping WHERE type='shared_drive'").fetchall()
    assert [r[0] for r in left] == ["MOVED"]


def test_a_stop_ends_the_reset_between_users(monkeypatch):
    """A Stop of b.'s reset ran on for 47 min (23 Nov 2026): the pool waited for every queued user."""
    import threading
    started, gate = [], threading.Event()

    def one(s, a, u, svc):
        started.append(u)
        gate.wait(5)
        return {"user": u, "drive": 0, "gmail": 0, "calendar": 0, "chat": 0}
    monkeypatch.setattr(reset_target, "reset_one", one)
    real = reset_target.futures.as_completed

    def interrupted(fs):
        raise KeyboardInterrupt
        yield from real(fs)
    monkeypatch.setattr(reset_target.futures, "as_completed", interrupted)
    st = type("S", (), {"target_domain": "t.com", "source_domain": "s.com"})()
    with pytest.raises(KeyboardInterrupt):
        reset_target.reset_all(st, None, [f"u{i}@t.com" for i in range(20)], ("drive",), 2)
    gate.set()
    assert len(started) <= 2


def test_a_reset_removes_mail_naming_the_source_that_google_imported():
    """Incident #268: DMS-delivered mail (no @seed.test id) survived every reset; 570 extras once a. was cleared."""
    class Call:
        def __init__(self, fn): self.fn = fn
        def execute(self): return self.fn()

    class Msgs:
        def __init__(self): self.box, self.queries = {"m1", "m2", "m3"}, []
        def list(self, userId, q, maxResults, includeSpamTrash=False):
            self.queries.append(q)
            return Call(lambda: {"messages": [{"id": i} for i in sorted(self.box)][:2]})
        def batchDelete(self, userId, body):
            return Call(lambda: self.box.difference_update(body["ids"]))

    class G:
        def __init__(self): self.m = Msgs()
        def users(self): return self
        def messages(self): return self.m
    purge = G()
    assert reset_target.remove_source_mail(None, "a.example", purge) == 3
    assert purge.m.box == set() and purge.m.queries[0] == "from:a.example OR to:a.example OR cc:a.example"


def test_the_contacts_the_ledger_maps_are_deleted_marker_or_not(tmp_path):
    """t16, 27 Nov 2026: a source contact without the seed marker was copied without it, outlived every reset, and the
    next run added a second one beside it."""
    import sqlite3
    from types import SimpleNamespace
    import reset_target
    path = tmp_path / "l.db"
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE id_mapping (source_user, source_id, target_id, type)")
    c.execute("CREATE TABLE identity_map (source_email, target_email)")
    c.execute("INSERT INTO identity_map VALUES ('u@a.example.com', 'u@b.example.com')")
    c.executemany("INSERT INTO id_mapping VALUES (?,?,?,?)", [
        ("u@a.example.com", "people/s1", "people/c1", "contact"), ("u@a.example.com", "people/s2", "people/c2", "contact"),
        ("u@a.example.com", "f", "t", "file"), ("v@a.example.com", "people/s3", "people/c3", "contact")])
    c.commit(); c.close()
    deleted = []

    def delete(resourceName):
        deleted.append(resourceName)
        if resourceName == "people/c2":
            return SimpleNamespace(execute=lambda: (_ for _ in ()).throw(RuntimeError("HttpError 404 notFound")))
        return SimpleNamespace(execute=lambda: {})

    auth = SimpleNamespace(target_people=lambda who: SimpleNamespace(people=lambda: SimpleNamespace(deleteContact=delete)))
    assert reset_target._delete_ledger_contacts(SimpleNamespace(db_path=str(path)), auth, "u@b.example.com") == 1
    assert set(deleted) == {"people/c1", "people/c2"}


def test_reset_deletes_marked_and_fixture_contacts_whose_mapping_was_lost(tmp_path):
    """F-suspend (VM, 28 Nov 2026): nine "Campaign Added..." copies with no mapping survived every reset of t08."""
    import sqlite3
    from types import SimpleNamespace
    import reset_target
    path = tmp_path / "l.db"
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE id_mapping (source_user, source_id, target_id, type)")
    c.execute("CREATE TABLE identity_map (source_email, target_email)")
    c.commit(); c.close()
    people_on_target = [
        {"resourceName": "people/m1", "clientData": [{"key": "bitport.source", "value": "people/s9"}]},
        {"resourceName": "people/f1", "names": [{"givenName": "Campaign", "familyName": "Added1795088064"}]},
        {"resourceName": "people/keep", "names": [{"givenName": "Someone", "familyName": "Real"}]},
    ]
    deleted = []
    people = SimpleNamespace(
        deleteContact=lambda resourceName: deleted.append(resourceName) or SimpleNamespace(execute=lambda: {}),
        connections=lambda: SimpleNamespace(list=lambda **k: SimpleNamespace(execute=lambda: {"connections": people_on_target})))
    auth = SimpleNamespace(target_people=lambda who: SimpleNamespace(people=lambda: people))
    assert reset_target._delete_ledger_contacts(SimpleNamespace(db_path=str(path)), auth, "u@b.example.com") == 2
    assert deleted == ["people/m1", "people/f1"]


def test_reset_deletes_the_targets_copies_of_the_users_source_tasks_in_any_list(tmp_path):
    """err:tasks.untitled (VM, 28-29 Nov 2026): two copies with no mapping sat in c07's default list through every
    reset (seed.reset_tasks deletes only the seeder's own list) and read as duplicates on the next run."""
    import sqlite3
    from types import SimpleNamespace
    import reset_target
    path = tmp_path / "l.db"
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE identity_map (source_email, target_email)")
    c.execute("INSERT INTO identity_map VALUES ('u@a.example.com', 'u@b.example.com')")
    c.commit(); c.close()

    def svc(lists):
        deleted = []
        ex = lambda v: SimpleNamespace(execute=lambda: v)      # noqa: E731
        return deleted, SimpleNamespace(
            tasklists=lambda: SimpleNamespace(list=lambda **k: ex({"items": [{"id": i} for i in lists]})),
            tasks=lambda: SimpleNamespace(
                list=lambda tasklist, **k: ex({"items": lists[tasklist]}),
                delete=lambda tasklist, task: deleted.append(task) or ex({})))
    _, src = svc({"S1": [{"id": "s1", "title": "Parent task"}, {"id": "s2", "title": "Subtask"}]})
    deleted, tgt = svc({"default": [{"id": "t1", "title": "Parent task"}, {"id": "t2", "title": "Subtask"},
                                    {"id": "t3", "title": "the user's own reminder"}]})
    auth = SimpleNamespace(source_tasks=lambda u: src, target_tasks=lambda u: tgt)
    assert reset_target._delete_migrated_tasks(SimpleNamespace(db_path=str(path)), auth, "u@b.example.com") == 2
    assert deleted == ["t1", "t2"]                      # copies of the source's tasks; nothing else
