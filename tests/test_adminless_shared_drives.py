"""Shared drives without an administrator of the old Workspace (lesson 272). Nobody there is told of every drive, and people are in
other organisations' drives too: whose a drive is, and as whom it is read, migrated, counted and left again."""
import types

import pytest

import discovery
import drive_engine
import main
import parity_gate
import shared_drives
from config import NO_SERVICE
from db import bulk_seed_identities

OLD, NEW = "{}@tenanta.com".format, "{}@tenantb.com".format
ANN, BEN, DAN, THEM, ADMIN = OLD("ann"), OLD("ben"), OLD("dan"), "boss@partner.example", NEW("admin")


@pytest.fixture
def w(auth, db, settings, tmp_path, monkeypatch):
    """Ann and Ben signed in, Dan never did. One stand-in holds every drive; who is not in one does not see it."""
    monkeypatch.setattr(drive_engine, "MTIME_RECHECK_ROUNDS", 1)
    monkeypatch.setattr(drive_engine, "STAGING_SETTLE_SEC", 0)
    monkeypatch.setattr(shared_drives, "time", types.SimpleNamespace(sleep=lambda s: None))
    bulk_seed_identities(db, [(OLD(n), NEW(n)) for n in ("ann", "ben")])
    signed = tmp_path / "signed-in"
    signed.mkdir()
    settings.source_auth, settings.source_admin, settings.target_admin = "user", "", ADMIN
    settings.user_token_dir, settings.max_retries = str(signed), 0
    src, tgt = auth.source_drive(ANN, writable=True), auth.target_drive(ADMIN)
    for n in ("ben", "dan"):
        auth._svcs[("source", "drive", OLD(n))] = src
    for n in ("ann", "ben", "dan"):
        auth._svcs[("target", "drive", NEW(n))] = tgt

    def sign_in(*who):
        for u in who:
            (signed / f"{u}.json").write_text("{}")
        db.__dict__.pop("_our_drives", None)      # asked once a run

    def drive(did, members, changed_by=()):
        src.shared_drives[did] = {"id": did, "name": did.title()}
        for who, role in members.items():
            src.add_permission(did, "user", role, email=who)
        for i, who in enumerate(changed_by):
            src.store[src.add_binary(f"{did}{i}.pdf", did, b"x" * 10)]["lastModifyingUser"] = {"emailAddress": who}

    def ours():
        db.__dict__.pop("_our_drives", None)
        return shared_drives.ours(auth, db, settings)

    sign_in(ANN, BEN)
    return types.SimpleNamespace(src=src, tgt=tgt, drive=drive, ours=ours, sign_in=sign_in, signed=signed, args=(auth, db, settings),
                                 db=db, auth=auth, settings=settings, new=lambda: sorted(d["name"] for d in tgt.shared_drives.values()
                                                                                         if not d["name"].startswith("MIGRATION")))


@pytest.mark.parametrize("members, changed_by, asked", [
    ({ANN: "organizer", THEM: "writer"}, [], ANN),
    ({DAN: "organizer", BEN: "writer"}, [THEM], BEN),                 # its manager never signed in
    ({"": "organizer", ANN: "writer"}, [], ANN),                      # a deleted account's leftover manages it: nothing to go by
    ({THEM: "organizer", ANN: "writer"}, [ANN], None),                # a partner's, in which Ann works
    ({THEM: "organizer", BEN: "fileOrganizer", ANN: "reader"}, [BEN], None),
    ({THEM: "organizer", ANN: "reader"}, [THEM], None),               # nobody who signed in may see who is in it
    ({DAN: "organizer", BEN: "commenter"}, [THEM, DAN], BEN),         # the same, and one of ours worked in it
    ({DAN: "organizer", BEN: "reader"}, [], BEN),                     # the same, and nothing says whose: named, never left out
    ({ANN: "writer", BEN: "organizer"}, [], ANN),                     # both are in it: asked of one
])
def test_whose_a_drive_is(w, members, changed_by, asked):
    w.drive("sales", members, changed_by)
    assert w.ours() == ({"sales": asked} if asked else {})
    got = {m.admin_user: [d["id"] for d in m.list_source_drives(True)] for m in shared_drives.migrators(*w.args)}
    assert got == {who: ["sales"] if who == asked else [] for who in (ANN, BEN)}


@pytest.mark.parametrize("unread, as_what", [("permissions.list", "writer"), ("drives.list", "writer"), ("files.list", "reader")])
def test_what_google_does_not_answer_decides_nothing(w, unread, as_what):
    """A partner's drive in which Ann works. While Google did not say who manages it, the next best question made it ours: the
    partner's whole drive would have arrived as the client's own. Where that failed too, it stood among the failures for good
    (lesson 306)."""
    w.drive("partner", {THEM: "organizer", ANN: as_what}, [ANN if as_what == "writer" else THEM])
    w.src.fail_next(unread, 500, "backendError", 1)
    main._migrate_shared_drives(w.db, w.auth, w.settings)
    assert w.new() == []
    [left] = parity_gate.assess(w.db.conn)["differences"]      # not settled, and said so, until a run can tell
    assert left["kind"] == "run.failed" and "could not be read" in left["detail"]
    # Nor is it an outsider's meanwhile, whose files are seen to one by one.
    assert "partner" in set(shared_drives.ours(*w.args)) | shared_drives.undecided(w.db, {"partner"})
    w.sign_in()
    main._migrate_shared_drives(w.db, w.auth, w.settings, True)
    assert w.new() == [] and not parity_gate.assess(w.db.conn)["differences"]
    assert w.ours() == {} and not shared_drives.undecided(w.db, {"partner"})


def test_an_own_drive_google_says_nothing_about_comes_with_the_next_run(w):
    w.drive("sales", {DAN: "organizer", ANN: "writer", BEN: "writer"}, [BEN])
    w.src.fail_next("permissions.list", 500, "backendError", 2)      # Ann's question and Ben's
    main._migrate_shared_drives(w.db, w.auth, w.settings)
    assert w.new() == []
    w.sign_in()
    main._migrate_shared_drives(w.db, w.auth, w.settings, True)
    assert w.new() == ["Sales"] and not parity_gate.assess(w.db.conn)["differences"]


def test_who_lost_their_drive_is_asked_nothing_more(w, monkeypatch):
    """Ann's Drive goes away between the list of her drives and the question whose they are: Ben, who is in Sales too, is asked, and
    from the next run on nobody acts as her (lesson 316)."""
    w.drive("sales", {DAN: "organizer", ANN: "writer", BEN: "reader"}, [BEN])
    real = shared_drives.SharedDriveMigrator._members

    def members(mig, drive_id, *a, **k):
        if mig.admin_user == ANN:
            raise RuntimeError('exhausted 6 retries on HTTP 401 (authError): "Active session is invalid. Error code: 4"')
        return real(mig, drive_id, *a, **k)
    with monkeypatch.context() as m:
        m.setattr(shared_drives.SharedDriveMigrator, "_members", members)
        assert w.ours() == {"sales": BEN}
    w.db.log_audit(ANN, ANN, "drive", NO_SERVICE, "")
    mig = next(m for m in shared_drives.migrators(*w.args) if m.admin_user == BEN)
    assert mig._can_act(BEN) and not mig._can_act(ANN)


def test_one_migrated_stays_ours_when_everybody_in_it_signed_out(w):
    """Ben holds a file of it. With Ann gone nobody was told of the drive any more, and his file was an outsider's."""
    w.drive("sales", {ANN: "organizer"}, [ANN])
    main._migrate_shared_drives(w.db, w.auth, w.settings)
    (w.signed / f"{ANN}.json").unlink()
    w.src.shared_drives.pop("sales")      # what Ben is told
    assert w.ours() == {"sales": ""} and w.new() == ["Sales"]


def test_one_already_migrated_stays_ours(w):
    """Its manager of ours left it and a partner's people took over: what changes in it still has to follow."""
    w.drive("sales", {THEM: "organizer", ANN: "writer"}, [THEM])
    w.drive("plans", {THEM: "organizer", BEN: "reader"}, [THEM])
    assert w.ours() == {}
    for d in ("sales", "plans"):
        w.db.record_mapping(ANN, d, f"new-{d}", "shared_drive")
    assert w.ours() == {"sales": ANN, "plans": BEN}


def test_bitports_own_drives_over_there_are_not_the_old_workspaces(w):
    """Copies pass through a drive of the new Workspace in which the old account is a manager."""
    w.drive("passing", {ANN: "organizer"}, [ANN])
    w.tgt.shared_drives["passing"] = w.src.shared_drives["passing"]
    assert w.ours() == {}
    w.src.shared_drives["passing"]["name"] = "MIGRATION-STAGING-ann"      # the new side's list cannot be had: its name tells
    w.auth.target_drive = lambda *a: 1 / 0
    assert w.ours() == {}


def test_a_sign_in_that_ended_leaves_the_others_drives(w):
    w.drive("sales", {ANN: "organizer"})
    w.drive("plans", {BEN: "organizer"})
    w.auth.source_drive = lambda user, writable=False, real=w.auth.source_drive: real(user, writable) if user == BEN else 1 / 0
    assert w.ours() == {"plans": BEN}


def test_an_administrator_is_told_of_every_drive_of_their_own(w, caplog):
    """One made since the last scan counted as an outsider's: what lies in it was shared again one by one, or copied again."""
    w.settings.source_auth, w.settings.source_admin = "admin", ANN
    w.drive("sales", {DAN: "organizer"})
    assert w.ours() == {"sales": ANN}
    w.db.conn.execute(discovery.SHARED_DRIVE_TABLE)
    w.db.conn.execute("INSERT INTO discovery_shared_drives (drive_id) VALUES ('scanned')")
    w.auth.source_drive = lambda *a, **k: 1 / 0      # the administrator has no Drive of their own: the last scan answers
    assert w.ours() == {"scanned": ANN} and "could not be listed" in caplog.text


def test_only_the_old_workspaces_own_are_counted_and_migrated(w):
    w.drive("sales", {ANN: "organizer", BEN: "writer"}, [BEN])
    w.drive("partner", {THEM: "organizer", ANN: "writer"}, [ANN])
    w.drive("archive", {DAN: "organizer", BEN: "reader"}, [DAN])
    rows = {r["drive_id"]: r for r in discovery.scan_shared_drives(*w.args)}
    assert set(rows) == {"sales", "archive"} and rows["sales"]["file_count"] == 1 and rows["sales"]["read_as"] == ANN
    assert rows["archive"]["error"]
    main._migrate_shared_drives(w.db, w.auth, w.settings)
    assert w.new() == ["Sales"] and len(w.tgt.by_name("sales0.pdf")) == 1
    left = [d for d in parity_gate.assess(w.db.conn)["differences"]]
    assert [(d["kind"], d["how"], d["item"]) for d in left] == [("shared_drive.not_copied", "person", "archive")]
    assert "Have one of its managers sign in" in left[0]["detail"] and "403" not in left[0]["detail"]

    w.sign_in(DAN)      # who manages it: the next catch-up migrates it, and nothing is said of it any more
    main._migrate_shared_drives(w.db, w.auth, w.settings, True)
    assert w.new() == ["Archive", "Sales"] and len(w.tgt.by_name("archive0.pdf")) == 1
    assert not parity_gate.assess(w.db.conn)["differences"]


def test_the_new_administrator_leaves_at_the_approval_and_comes_back(w):
    """They stayed a manager of every drive, for good."""
    w.drive("sales", {ANN: "organizer", BEN: "writer"}, [BEN])
    w.drive("gone", {ANN: "organizer"}, [ANN])
    main._migrate_shared_drives(w.db, w.auth, w.settings)
    del w.src.shared_drives["gone"], w.src.perms["gone"]      # deleted since: who was in it cannot be asked
    there = {w.tgt.shared_drives[d]["name"]: d for d in w.tgt.shared_drives}
    members = lambda name: {p["emailAddress"]: p["role"] for p in w.tgt.perms[there[name]]}      # noqa: E731
    assert members("Sales") == {ADMIN: "organizer", NEW("ann"): "organizer", NEW("ben"): "writer"}
    said = shared_drives.release_copying_admin(w.auth, w.db, w.settings)
    assert members("Sales") == {NEW("ann"): "organizer", NEW("ben"): "writer"} and members("Gone")[ADMIN] == "organizer"
    assert sorted(s.split(":")[0] for s in said) == ["Gone", "Sales"]
    shared_drives.rejoin_copying_admin(w.auth, w.db, w.settings)
    assert members("Sales")[ADMIN] == "organizer"


def test_who_is_in_a_drive_only_through_a_group_reads_it(w):
    mig = shared_drives.migrators(*w.args)[0]
    assert mig.admin_user == ANN and mig.readers([{"type": "group", "role": "writer", "emailAddress": OLD("team")}]) == [ANN]
