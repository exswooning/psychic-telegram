"""A shared drive after its migration (lessons 248 to 251): a catch-up brings what changed in the old drive, its members, name
and restrictions as well as its files, and leaves what people did in the new one. Then the check and the repair of it (267, 268).
test_drive_histories plays both sides of a drive at random; these name what was wrong."""
import copy
import json
from types import SimpleNamespace

import pytest

import drive_engine
import fidelity_audit
import finding_repairs
import form_deep_check
import main
import mirror
import shared_drives
import tenant_verify
import verify_sample
from db import bulk_seed_identities
from known_issues import classify, classify_failure
from tests.test_old_account_without_it import Without

OLD, NEW = "{}@tenanta.com", "{}@tenantb.com"
BOSS, BOSS_NEW, GUEST = OLD.format("boss"), NEW.format("boss"), "guest@partner.com"
LATER, THEIRS = "2098-01-01T00:00:00Z", "2099-01-02T00:00:00Z"
CLOSED = {"domainUsersOnly": True, "driveMembersOnly": True, "adminManagedRestrictions": True,
          "sharingFoldersRequiresOrganizerPermission": True, "copyRequiresWriterPermission": True,
          "downloadRestriction": {"restrictedForReaders": True, "restrictedForWriters": True}}


@pytest.fixture
def d(auth, db, settings, monkeypatch):
    """The drive "Finance", with its people; boss@ is the administrator on both sides and in no old drive."""
    people = ("alice", "bob", "carol", "dave")
    bulk_seed_identities(db, [(OLD.format(n), NEW.format(n)) for n in ("boss", *people)])
    settings.source_admin, settings.target_admin, settings.rewrite_drive_links = BOSS, BOSS_NEW, False
    monkeypatch.setattr(drive_engine, "MTIME_RECHECK_ROUNDS", 1)
    monkeypatch.setattr(drive_engine, "STAGING_SETTLE_SEC", 0)
    waited = []
    monkeypatch.setattr(shared_drives, "time", SimpleNamespace(sleep=waited.append))
    src, tgt = auth.source_drive(BOSS, writable=True), auth.target_drive(BOSS_NEW)
    for n in people:      # one drive, whoever looks at it
        auth._svcs[("source", "drive", OLD.format(n))], auth._svcs[("target", "drive", NEW.format(n))] = src, tgt
    src.shared_drives["old"] = {"id": "old", "name": "Finance"}
    for who, role in ((OLD.format("alice"), "organizer"), (OLD.format("bob"), "writer"), (OLD.format("carol"), "reader"),
                      (GUEST, "commenter")):
        src.add_permission("old", "user", role, email=who)

    def go(delta=True):
        for asked_once_a_run in ("_not_ended", "_our_drives"):
            db.__dict__.pop(asked_once_a_run, None)
        tgt.reset_calls()
        main._migrate_shared_drives(db, auth, settings, delta)

    def role(svc, drive, who, to):
        next(p for p in svc.perms[drive] if p["emailAddress"] == who)["role"] = to

    def repair(asked, found=None):
        settings.source_read_only, settings.unasked, tgt.calls = True, not asked, []
        st = copy.copy(settings)
        st.transfer_mode = "download_upload"      # as every repair runs
        return finding_repairs.repair_drive(auth, db, st, BOSS, found or out.check(), apply=True)

    new = lambda: next(iter(tgt.shared_drives))      # noqa: E731
    out = SimpleNamespace(
        src=src, tgt=tgt, go=go, db=db, auth=auth, settings=settings, new=new, role=role, waited=waited,
        members=lambda: {p["emailAddress"].split("@tenantb")[0]: p["role"] for p in tgt.perms[new()] if p["emailAddress"] != BOSS_NEW},
        signs_in=lambda who: auth.directory("target").users().patch(userKey=NEW.format(who), body={"lastLoginTime": THEIRS}).execute(),
        copy=lambda fid, kind="file": db.get_target_id(BOSS, fid, kind),
        rules=lambda: tgt.drives().get(driveId=new()).execute()["restrictions"],
        failed=lambda: [r[0] for r in db.conn.execute("SELECT error_message FROM audit_log WHERE status='FAILED'")],
        check=lambda: verify_sample.run(auth, db, settings, [BOSS], ("drive",), progress=lambda *_: None)["users"][BOSS]["drive"],
        whole=lambda: tenant_verify.TenantCheck(auth, db, settings).shared_drives()["differences"], repair=repair,
        writes=lambda: [m for m, _ in tgt.calls if m.split(".")[-1] not in ("list", "get", "get_media")])
    return out


# ------------------------------------------------------------------------------------------ who is in the drive (lesson 248)

@pytest.mark.parametrize("used", [False, True])
def test_who_was_let_in_given_another_role_or_taken_out_follows(d, used):
    """A catch-up only ever let people in: who had left the old drive went on opening everything in the new one."""
    d.go(False)
    assert d.members() == {"alice": "organizer", "bob": "writer", "carol": "reader", GUEST: "commenter"}
    if used:
        d.signs_in("alice")
    d.src.remove_permission("old", OLD.format("bob"))
    d.src.remove_permission("old", GUEST)
    d.role(d.src, "old", OLD.format("carol"), "writer")
    d.src.add_permission("old", "user", "reader", email=OLD.format("dave"))
    d.go()
    assert d.members() == {"alice": "organizer", "carol": "writer", "dave": "reader"} and not d.failed()
    d.go()
    assert not [m for m, _ in d.tgt.calls if m.startswith("permissions.") and m != "permissions.list"]


def test_what_somebody_did_in_the_new_drive_stays(d):
    """Who was taken out there was back within half an hour, and a role given there was put back."""
    d.go(False)
    d.signs_in("alice")
    d.tgt.remove_permission(d.new(), NEW.format("carol"))
    d.role(d.tgt, d.new(), NEW.format("bob"), "organizer")
    d.tgt.add_permission(d.new(), "user", "writer", email=NEW.format("erin"))
    there = {"alice": "organizer", "bob": "organizer", "erin": "writer", GUEST: "commenter"}
    d.go()
    assert d.members() == there
    d.role(d.src, "old", OLD.format("carol"), "writer")
    d.role(d.src, "old", OLD.format("bob"), "reader")
    d.go()
    d.src.remove_permission("old", OLD.format("bob"))
    d.go()
    assert d.members() == there


def test_who_was_taken_out_on_both_sides_is_let_in_again(d):
    """The record of what Bitport once gave them kept them out for good."""
    d.go(False)
    d.signs_in("alice")
    d.src.remove_permission("old", GUEST)
    d.tgt.remove_permission(d.new(), GUEST)
    d.go()
    d.src.add_permission("old", "user", "reader", email=GUEST)
    d.go()
    assert d.members()[GUEST] == "reader"


def test_who_stayed_by_somebody_here_is_let_in_again_from_there(d):
    """Given another role here, they stayed when the old drive let them go. The record of the first time kept the next out."""
    d.go(False)
    d.signs_in("alice")
    d.role(d.tgt, d.new(), GUEST, "writer")
    d.src.remove_permission("old", GUEST)
    d.go()
    assert d.members()[GUEST] == "writer"
    d.tgt.remove_permission(d.new(), GUEST)
    d.src.add_permission("old", "user", "reader", email=GUEST)
    d.go()
    assert d.members()[GUEST] == "reader"


def test_who_was_let_in_on_both_sides_is_the_new_ones_to_keep_or_take_out(d):
    d.go(False)
    d.signs_in("alice")
    for svc, drive, who in ((d.src, "old", OLD), (d.tgt, d.new(), NEW)):
        svc.add_permission(drive, "user", "writer", email=who.format("dave"))
        svc.add_permission(drive, "user", "writer", email="other@partner.com")
    d.go()
    d.src.remove_permission("old", OLD.format("dave"))
    d.tgt.remove_permission(d.new(), "other@partner.com")
    d.go()
    assert d.members()["dave"] == "writer" and "other@partner.com" not in d.members()


def test_who_left_with_their_old_account_keeps_the_new_drive(d):
    """After a domain switch the old accounts are deleted, and Google takes them off every old drive (lesson 246)."""
    d.go(False)
    d.src.remove_permission("old", OLD.format("bob"))
    d.auth.gone_accounts.add(OLD.format("bob"))
    d.go()
    assert d.members()["bob"] == "writer"


def test_the_last_manager_stays(d):
    d.go(False)
    d.role(d.tgt, d.new(), BOSS_NEW, "writer")
    d.src.remove_permission("old", OLD.format("alice"))
    d.go()
    assert d.members()["alice"] == "organizer"


def test_a_refused_change_is_named_and_made_later(d):
    """And what Bitport gave stays known: it is what tells its own role from one given there."""
    d.go(False)
    d.role(d.src, "old", OLD.format("bob"), "commenter")
    d.tgt.fail_next("permissions.update", status=403, reason="insufficientFilePermissions")
    d.go()
    assert d.members()["bob"] == "writer" and len(d.failed()) == 1 and "commenter on Finance" in d.failed()[0]
    d.go()
    assert d.members()["bob"] == "commenter" and not d.failed()


def test_records_from_before_become_the_drives_own(d):
    """They stood under the person's address, one for all their drives, and nothing went by them."""
    d.go(False)
    with d.db.write() as conn:
        conn.execute("DELETE FROM audit_log WHERE item_type='shared_drive_member'")
    d.db.log_audit(BOSS, NEW.format("carol"), "shared_drive_member", "SUCCESS", "reader on Finance")
    d.db.log_audit(BOSS, NEW.format("bob"), "shared_drive_member", "SUCCESS", "writer on Finance")
    d.db.log_audit(BOSS, OLD.format("bob"), "shared_drive_member", "SUCCESS", "writer on Finance as bob@tenantb.com, once their account existed")
    d.db.log_audit(BOSS, OLD.format("dave"), "shared_drive_member", "SKIPPED_UNMAPPED_IDENTITY", "no target account")
    d.signs_in("alice")
    d.src.remove_permission("old", OLD.format("carol"))
    d.src.add_permission("old", "user", "reader", email=OLD.format("dave"))
    d.go()
    assert d.members() == {"alice": "organizer", "bob": "writer", "dave": "reader", GUEST: "commenter"}
    assert not d.db.conn.execute("SELECT 1 FROM audit_log WHERE item_type='shared_drive_member' AND item_id NOT LIKE 'old%'").fetchall()


# ------------------------------------------------------------------------------------------------- its files (248 and 249)

@pytest.mark.parametrize("used", [False, True])
def test_what_changed_in_the_drives_files_follows(d, used):
    """A catch-up went through a drive as a first run does: what was there already was never looked at again."""
    a, b = (d.src.add_binary(f"{n}.pdf", parent="old", data=b"first") for n in "ab")
    d.go(False)
    if used:
        d.signs_in("bob")
        d.tgt.touch(d.copy(b), THEIRS, data=b"theirs", by=NEW.format("bob"))
    for fid in (a, b):
        d.src.touch(fid, LATER, data=b"second")
    d.src.rename(a, "a2.pdf")
    later = d.src.add_binary("later.pdf", parent=d.src.add_folder("2027", parent="old"), data=b"new")
    d.go()
    assert d.tgt.content[d.copy(a)] == b"second" and d.tgt.store[d.copy(a)]["name"] == "a2.pdf"
    assert d.tgt.content[d.copy(b)] == (b"theirs" if used else b"second")
    assert d.tgt.content[d.copy(later)] == b"new" and len(d.tgt.by_name("later.pdf")) == 1


def test_who_leaves_the_drive_can_open_nothing_in_it_any_more(d):
    """Every file had been shared with each member, so leaving the drive changed nothing for them (lesson 249)."""
    fid = d.src.add_binary("plan.pdf", parent=d.src.add_folder("Plans", parent="old"))
    d.src.add_permission(fid, "user", "reader", email="outside@x.com")
    d.go(False)
    copy = d.copy(fid)
    assert [p["emailAddress"] for p in d.tgt.perms[copy]] == ["outside@x.com"]
    who = lambda svc, f: {p["emailAddress"].split("@tenant")[0]: p["role"] for p in svc.access(f)}      # noqa: E731
    assert who(d.tgt, copy) == {**who(d.src, fid), "boss": "organizer"}
    d.src.remove_permission("old", OLD.format("bob"))
    d.go()
    assert who(d.tgt, copy) == {**who(d.src, fid), "boss": "organizer"} and "bob" not in who(d.tgt, copy)


# ------------------------------------------------------------------------------------------------- a drive once (lesson 250)

def test_a_drive_two_signed_in_people_are_in_arrives_once(d, tmp_path):
    """Without an administrator each person who signed in lists their drives: the second one's run made it again, whole."""
    fid = d.src.add_binary("plan.pdf", parent="old")
    for n in ("alice", "bob"):
        (tmp_path / f"{OLD.format(n)}.json").write_text(json.dumps({}))
    d.settings.source_auth, d.settings.user_token_dir = "user", str(tmp_path)
    for delta in (False, False, True):
        d.go(delta)
        assert len(d.tgt.shared_drives) == 1 and len(d.tgt.by_name("plan.pdf")) == 1 and not d.failed()
    (tmp_path / f"{OLD.format('alice')}.json").unlink()      # the first one withdrew: the other goes on with the same drive
    d.src.touch(fid, LATER, data=b"second")
    d.go()
    assert len(d.tgt.shared_drives) == 1 and [d.tgt.content[f["id"]] for f in d.tgt.by_name("plan.pdf")] == [b"second"]


def test_another_administrator_goes_on_with_the_same_drive(d):
    d.src.add_binary("plan.pdf", parent="old")
    d.go(False)
    d.settings.source_admin = OLD.format("alice")
    d.go(False)
    assert len(d.tgt.shared_drives) == 1 and len(d.tgt.by_name("plan.pdf")) == 1


def test_a_drive_deleted_in_the_new_workspace_stays_deleted(d):
    d.go(False)
    d.tgt.shared_drives.clear()
    d.go()
    assert not d.tgt.shared_drives and not d.failed()
    d.go(False)      # asked for as a whole: it says why nothing can be migrated
    assert not d.tgt.shared_drives and "Finance was deleted in the new Workspace" in d.failed()[0]
    assert classify_failure("shared_drive", d.failed()[0]) == "run.shared_drive_deleted"      # and what a person can do about it


def test_where_bitports_own_account_was_taken_out_it_says_so(d):
    d.go(False)
    d.tgt.remove_permission(d.new(), BOSS_NEW)
    d.go()
    assert BOSS_NEW in d.failed()[0] and "taken out of Finance" in d.failed()[0]
    assert classify_failure("shared_drive", d.failed()[0]) == "run.shared_drive_no_way_in"
    d.tgt.add_permission(d.new(), "user", "organizer", email=BOSS_NEW)
    d.go()
    assert not d.failed()


@pytest.mark.parametrize("somebody", [True, False])
def test_an_administrator_without_a_drive_is_named_only_where_somebody_is_in_a_drive(d, somebody):
    """Who is told of every shared drive of the old Workspace has no licence there, or nobody has any more: a failure that is
    nobody's, in a migration without shared drives, kept it from ever being confirmed (lesson 325)."""
    if not somebody:
        d.src.shared_drives.clear()
    d.auth._svcs[("source", "drive", BOSS)] = Without("drive")
    shared_drives.ours(d.auth, d.db, d.settings)
    assert ["could not be listed: boss@tenanta.com, its administrator, has no Drive there. Give them a licence" in f
            for f in d.failed()] == [True] * somebody
    d.auth._svcs[("source", "drive", BOSS)] = d.src      # given one
    d.go(False)
    shared_drives.ours(d.auth, d.db, d.settings)
    assert not d.failed() and len(d.tgt.shared_drives) == somebody


# --------------------------------------------------------------------------------------- its name and restrictions (lesson 251)

@pytest.mark.parametrize("closed", [CLOSED, {"driveMembersOnly": True}, {"copyRequiresWriterPermission": True}])
def test_a_closed_drive_arrives_closed(d, closed):
    """It arrived as open as Google makes a new drive: what only members could open could be shared with anybody. Google takes
    no restrictions when it makes a drive, and says for half a minute that the drive does not exist."""
    d.src.shared_drives["old"]["restrictions"] = closed
    d.src.add_binary("plan.pdf", parent="old")
    d.tgt.drive_updates_refused = 2
    d.go(False)
    assert not d.failed() and d.waited == [10, 10]
    now = d.rules()
    assert {k: now[k] for k in closed} == closed
    done = [m for m, _ in d.tgt.calls]
    assert max(i for i, m in enumerate(done) if m == "drives.update") < min(done.index("permissions.create"), done.index("files.create"))


def test_a_drive_that_cannot_be_closed_gets_nobody_and_nothing(d):
    d.src.shared_drives["old"]["restrictions"] = {"driveMembersOnly": True}
    d.src.add_binary("plan.pdf", parent="old")
    d.tgt.fail_next("drives.update", status=403, reason="teamDrivesRestrictionNotAllowed")
    d.go(False)
    assert d.failed() and not d.members() and not d.tgt.by_name("plan.pdf")
    d.go(False)
    assert not d.failed() and d.rules()["driveMembersOnly"] and d.tgt.by_name("plan.pdf")


def test_a_stricter_new_workspace_is_not_opened(d):
    """Its administrator closed new drives there; only what the old drive closes later is Bitport's to send."""
    d.go(False)
    d.tgt.shared_drives[d.new()]["restrictions"] = {"domainUsersOnly": True}
    d.src.shared_drives["old"]["restrictions"] = {"driveMembersOnly": True}
    d.go()
    assert d.rules()["domainUsersOnly"] and d.rules()["driveMembersOnly"]


@pytest.mark.parametrize("used", [False, True])
def test_a_later_name_and_restriction_follow_unless_changed_there(d, used):
    d.go(False)
    if used:
        d.signs_in("alice")
    d.src.shared_drives["old"].update(name="Finance 2027", restrictions={"driveMembersOnly": True})
    d.go()
    there = lambda: (d.tgt.shared_drives[d.new()]["name"], d.rules()["driveMembersOnly"])      # noqa: E731
    assert there() == ("Finance 2027", True)
    if used:
        d.tgt.shared_drives[d.new()]["name"] = "Accounts"
        d.go()
        assert there() == ("Accounts", True)
    d.src.shared_drives["old"].update(name="Finance", restrictions={})
    d.go()
    assert there() == ("Accounts" if used else "Finance", False)


# ------------------------------------------------------------------------------------------- the repair after a check (267)

@pytest.fixture
def r(d):
    """Of the migrated drive, a share of the plan is lost, and the folder with the deed in it, which a shortcut points at."""
    d.plan, d.box = d.src.add_binary("plan.pdf", parent="old"), d.src.add_folder("Deeds", parent="old")
    d.deed = d.src.add_binary("deed.pdf", parent=d.box, data=b"signed")
    d.link = d.src.add_shortcut("to the deed", d.deed, parent="old")
    d.src.add_permission(d.plan, "user", "writer", email=OLD.format("dave"))
    d.go(False)
    assert not d.check()["differences"] and not d.check()["missing"]
    gone = d.copy(d.box, "folder")
    d.tgt.remove_permission(d.copy(d.plan), NEW.format("dave"))
    for fid in (gone, d.copy(d.deed)):
        d.tgt.store.pop(fid)
    return d


@pytest.mark.parametrize("used", [False, True])
def test_the_repair_puts_right_what_is_in_a_drive_unless_people_work_there(r, used):
    """It asked every file for its owner. Nobody owns what is in a shared drive, so nothing in one was ever put right. Whether
    people work there was asked of the administrator, whose drive it is not."""
    if used:
        r.signs_in("alice")
        out = r.repair(asked=False)
        assert [x["reason"] for x in out["needsPerson"]] == [finding_repairs.IN_A_USED_DRIVE]
        assert not r.writes() and len(r.check()["missing"]) == 2
    out = r.repair(asked=used)
    assert not out["needsPerson"] and not out["errors"] and not out["recopy_missing"]["errors"]
    found = r.check()
    assert not found["differences"] and not found["missing"] and not found["notCopied"]
    (deed,) = r.tgt.by_name("deed.pdf")
    assert r.tgt.content[deed["id"]] == b"signed" and deed["parents"] == [r.copy(r.box, "folder")]
    (link,) = (x for x in r.tgt.by_name("to the deed") if not x.get("trashed"))      # Google lets nobody point one elsewhere
    assert link["shortcutDetails"]["targetId"] == deed["id"]


def test_a_drive_bitports_account_was_taken_out_of_is_not_migrated_twice(r):
    """Everything in it reads as deleted then."""
    r.tgt.remove_permission(r.new(), BOSS_NEW)
    for fid in [r.copy(r.plan)]:
        r.tgt.store.pop(fid)
    out = r.repair(asked=True)
    assert out["recopy_missing"]["recopied"] == 0 and not r.writes() and len(r.tgt.shared_drives) == 1


# ------------------------------------------------------------------------------- the check of what lies in a drive (lesson 268)

@pytest.fixture
def c(d):
    """The migrated drive with a plan, a deed in a folder and a note that somebody commented on."""
    d.plan, d.box = d.src.add_binary("plan.pdf", parent="old"), d.src.add_folder("Deeds", parent="old")
    d.deed, d.note = d.src.add_binary("deed.pdf", parent=d.box, data=b"signed"), d.src.add_native("note", parent="old")
    d.src.add_comment(d.note, "please check")
    d.src.add_permission("old", "user", "reader", email=OLD.format("erin"))      # who has no new account
    d.go(False)
    d.clean = lambda: (lambda x: (x["checked"], x["identical"], x["differences"], x["missing"], x["errors"],
                                  x.get("goneFromSource")) == (4, 4, [], [], [], None))(d.check())
    d.said = lambda: {i["item"]: i["diffs"] for i in d.check()["differences"]}
    return d


def test_what_lies_in_a_drive_the_administrator_is_not_in_is_compared(c):
    """To whoever is not in a shared drive nothing in it exists: the check called all of it deleted in the old Workspace, and a
    client's drive was never compared (infinexcreation.com, 1 Jan 2027)."""
    assert c.clean() and not c.whole()
    c.tgt.rename(c.copy(c.plan), "another.pdf")
    c.tgt.comment_store.pop(c.copy(c.note))
    c.tgt.store[c.copy(c.deed)]["trashed"] = True
    found = c.check()
    said = {i["item"]: " ".join(i["diffs"]) for i in found["differences"]}
    assert "name differs" in said.pop("plan.pdf") and "omment" in " ".join(said.values()) and len(said) == 1
    assert [m["source"] for m in found["missing"]] == [c.deed] and not found["errors"]


@pytest.mark.parametrize("used", [False, True])
def test_who_is_not_in_the_new_drive_is_named_once_and_let_in_again_unless_people_work_there(c, used):
    """A drive's members stand on every file in it, and nothing put one back."""
    if used:
        c.signs_in("alice")
    c.tgt.remove_permission(c.new(), NEW.format("carol"))
    c.role(c.tgt, c.new(), GUEST, "reader")
    (diffs,) = c.said().values()
    assert list(c.said()) == ["Finance (shared drive)"] and len(diffs) == 3 and "carol" in "".join(diffs) and "erin" not in "".join(diffs)
    assert next(x["status"] for x in c.check()["checks"] if x["key"] == "drive.permissions") == "DIFFERENCES"
    out = c.repair(asked=False)
    if used:
        assert [x["reason"] for x in out["needsPerson"]] == [finding_repairs.IN_A_USED_DRIVE] and not c.writes() and not c.clean()
        out = c.repair(asked=True)
    assert not out["needsPerson"] and not out["errors"] and c.clean()
    assert c.members() == {"alice": "organizer", "bob": "writer", "carol": "reader", GUEST: "commenter"}


def test_who_was_let_in_there_is_named_once_and_stays(c):
    c.tgt.add_permission(c.new(), "user", "writer", email="other@partner.com")
    assert list(c.said()) == ["Finance (shared drive)"] and "other@partner.com" in c.said()["Finance (shared drive)"][0]
    assert not c.repair(asked=True)["errors"] and "other@partner.com" in c.members()


@pytest.mark.parametrize("was", [None, "reader"])
def test_a_drive_is_compared_after_the_approval_too(c, was):
    """Bitport's own account leaves the new drive then, or has its old role again. Until then it manages it, and is not named."""
    if was:
        c.src.add_permission("old", "user", was, email=BOSS)
        c.go()
        assert c.tgt.access(c.new())
    assert c.clean() and not c.whole()
    assert len(shared_drives.release_copying_admin(c.auth, c.db, c.settings)) == 1
    assert {p["emailAddress"]: p["role"] for p in c.tgt.perms[c.new()]}.get(BOSS_NEW) == was
    assert c.clean() and not c.whole()
    c.tgt.rename(c.copy(c.plan), "another.pdf")
    assert list(c.said()) == ["plan.pdf"] and c.whole()


def test_a_deleted_drive_is_told_from_one_that_nobody_can_open(c):
    c.src.fail_next("permissions.list", status=403, reason="insufficientFilePermissions")
    found = c.check()
    assert len(found["errors"]) == 1 and "old" in found["errors"][0] and "goneFromSource" not in found and not found["missing"]
    c.src.perms["old"].clear()      # everybody has left it
    found = c.check()
    assert len(found["errors"]) == 1 and "nobody in the old shared drive" in found["errors"][0] and "goneFromSource" not in found
    assert classify("drive", found["errors"][0]) == "drive.shared_drive_unread"
    c.src.shared_drives.clear()
    for fid in (c.plan, c.box, c.deed, c.note, "old"):
        c.src.store.pop(fid, None), c.src.perms.pop(fid, None)
    found = c.check()
    assert found["goneFromSource"] == 4 and not found["errors"] and not found["differences"] and not found["missing"]


def test_the_mirror_bins_no_copy_whose_original_still_lies_in_a_drive(c):
    """Its last question before the bin was asked as the administrator, to whom everything in the drive is gone."""
    ask = lambda: mirror.apply_deletion(c.auth, c.db, {"service": "drive", "source_user": BOSS, "target_user": BOSS_NEW,      # noqa: E731
                                                       "item_id": c.plan, "target_id": c.copy(c.plan)})
    assert ask() == (False, "live on the source: not deleted") and not c.tgt.store[c.copy(c.plan)].get("trashed")
    c.src.store.pop(c.plan)
    assert ask()[0] and c.tgt.store[c.copy(c.plan)]["trashed"]


def test_the_forms_check_and_the_file_audit_read_the_drive_too(c, monkeypatch):
    """Every file in it was unreadable to them."""
    monkeypatch.setattr(fidelity_audit.time, "sleep", lambda s: None)
    assert form_deep_check.check_user_forms(c.auth, c.db, BOSS, BOSS_NEW) == []
    assert fidelity_audit.audit_user(c.auth, c.db, c.settings, BOSS, BOSS_NEW, say=lambda *_: None) == {"files": 3, "byKind": {}}


def test_without_an_administrator_another_member_who_signed_in_can_read_it(d, tmp_path):
    """The drive stands on the records of whoever brought it, who may have left it since."""
    fid = d.src.add_binary("plan.pdf", parent="old")
    for n in ("alice", "bob"):
        (tmp_path / f"{OLD.format(n)}.json").write_text(json.dumps({}))
    d.settings.source_auth, d.settings.user_token_dir = "user", str(tmp_path)
    d.go(False)
    who = d.db.conn.execute("SELECT source_user FROM id_mapping WHERE source_id=?", (fid,)).fetchone()[0]
    d.src.remove_permission("old", who)
    other = next(OLD.format(n) for n in ("alice", "bob") if OLD.format(n) != who)
    found = verify_sample.run(d.auth, d.db, d.settings, [who], ("drive",), progress=lambda *_: None)["users"][who]["drive"]
    assert (found["checked"], found["identical"], found["errors"]) == (1, 1, []), other


def test_a_drives_own_ban_is_not_each_files(d):
    """Google reads each file in a drive that forbids downloads as closed, and every copy got a ban of its own, which would
    have outlived the drive's (lesson 270)."""
    d.src.shared_drives["old"]["restrictions"] = {"copyRequiresWriterPermission": True, "downloadRestriction": {
        "restrictedForReaders": True, "restrictedForWriters": False}}
    plain, shut = (d.src.add_binary(n, "old", data=b"x") for n in ("plain.pdf", "shut.pdf"))
    d.src.store[shut]["copyRequiresWriterPermission"] = True
    d.go(False)
    own = lambda fid: bool(d.tgt.store[d.copy(fid)].get("copyRequiresWriterPermission"))      # noqa: E731
    assert (own(plain), own(shut)) == (False, True) and d.rules()["copyRequiresWriterPermission"] and d.whole() == []
    d.src.shared_drives["old"]["restrictions"] = {}
    d.src.store[shut]["copyRequiresWriterPermission"] = False
    d.go()
    assert (own(plain), own(shut)) == (False, False) and not d.rules()["copyRequiresWriterPermission"] and d.whole() == []


def test_each_members_stars_and_colours_arrive(d):
    """What lies in a shared drive is nobody's own, and everybody in it has their own stars there, and their own colours for
    its folders: all of them were lost. One member's colours were given to Bitport's own account instead (lesson 269)."""
    box, plan, red, green = d.src.add_folder("box", "old"), d.src.add_binary("plan.pdf", "old", data=b"x"), "#ac725e", "#16a765"
    for who, what, mark in (("alice", box, {"starred": True, "folderColorRgb": red}), ("alice", plan, {"starred": True}),
                            ("bob", box, {"folderColorRgb": green}), ("carol", plan, {"starred": True})):
        d.auth.source_drive(OLD.format(who), writable=True).files().update(fileId=what, body=mark).execute()
    for delta in (False, True):
        main._after_drive(d.db, d.auth, d.settings, None, False, delta)
        sees = lambda who: [{k: f[k] for k in ("starred", "folderColorRgb") if f.get(k)} for f in (      # noqa: E731
            d.auth.target_drive(NEW.format(who)).files().get(fileId=d.copy(*i)).execute() for i in ((box, "folder"), (plan, "file")))]
        assert {who: sees(who) for who in ("alice", "bob", "carol", "boss")} == {
            "alice": [{"starred": True, "folderColorRgb": red}, {"starred": True}], "bob": [{"folderColorRgb": green}, {}],
            "carol": [{}, {"starred": True}], "boss": [{}, {}]}
    assert d.whole() == [] and d.check()["differences"] == []
