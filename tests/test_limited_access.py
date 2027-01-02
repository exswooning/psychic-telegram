"""A folder that only chosen people may open, whoever the folder above it is shared with (Google calls it limited access). Its
copy arrived open to all of them (lesson 256)."""
import json

import pytest

import acl_audit
import acl_reconcile
import finding_repairs
import fidelity_audit
import parity_gate
import resolve_failures
import tenant_verify
import verification_coverage
from drive_engine import DriveMigrator
from resilience import DailyQuotaGuard
from tests.conftest import SRC_USER, TGT_USER
from tests.fakes import LIMITED, _DriveFiles, http_error
from tests.test_account_in_use import _signs_in
from tests.test_catch_up_both_sides import BOB, BOB_NEW, CLIENT, d  # noqa: F401
from tests.test_colleagues_folders import c  # noqa: F401
from tests.test_mirror import cycle
from tests.test_shared_drives_follow import GUEST
from tests.test_shared_drives_follow import NEW as AT
from tests.test_shared_drives_follow import d as drive  # noqa: F401


def _limit(svc, fid, on=True):
    svc.store[fid][LIMITED] = on
    svc._mark(fid)


def _opens(svc, fid):
    """Who can open an item, and as what. Who only sees that a closed folder is there cannot."""
    return {p["emailAddress"]: p["role"] for p in svc.access(fid) if p["role"] not in ("owner", "organizer") and p.get("view") != "metadata"}


@pytest.fixture
def w(c):  # noqa: F811
    """`plans`, which Bob may open, and in it `pay`, which only the client may; a file in each."""
    c.plans = c.src.add_folder("plans")
    c.src.add_permission(c.plans, "user", "writer", email=BOB)
    c.pay = c.src.add_folder("pay", parent=c.plans)
    c.src.add_permission(c.pay, "user", "reader", email=CLIENT)
    c.open, c.slip = (c.src.add_binary(f"{n}.pdf", parent=p, data=n.encode()) for n, p in (("open", c.plans), ("slip", c.pay)))
    c.opens = lambda sid, kind="file": _opens(c.tgt, c.copy(sid, kind))
    c.findings = lambda: _findings(c)
    return c


def _findings(c):  # noqa: F811
    """What every check of a person's Drive says of it."""
    from verify_sample import Verifier
    v = Verifier(c.auth, c.db, c.settings, SRC_USER, TGT_USER)
    res = v.drive()
    verification_coverage.drive(v, res)
    audit = acl_audit.audit_user(c.auth, c.db, c.settings, SRC_USER, TGT_USER)
    fidelity = fidelity_audit.audit_user(c.auth, c.db, c.settings, SRC_USER, TGT_USER, workers=1, say=lambda *a: None)
    return [y for x in res["differences"] for y in x["diffs"]] + res["extras"] + res["missing"] + audit["detail"] + list(fidelity["byKind"])


def _refuses(monkeypatch):
    update = _DriveFiles._update

    def refused(self, fileId, body=None, **kw):
        if LIMITED in (body or {}):
            raise http_error(403, "insufficientFilePermissions", "The user does not have sufficient permissions for this file.")
        return update(self, fileId, body, **kw)
    monkeypatch.setattr(_DriveFiles, "_update", refused)


# ------------------------------------------------------------------------------------------------------------ a closed folder

def test_it_arrives_closed(w):
    deep = w.src.add_folder("deeper", parent=w.pay)
    fid = w.src.add_binary("deep.pdf", parent=deep)
    _limit(w.src, w.pay)
    w.go(False)
    assert w.opens(w.pay, "folder") == w.opens(w.slip) == w.opens(fid) == {CLIENT: "reader"}
    assert w.opens(w.plans, "folder") == w.opens(w.open) == {BOB_NEW: "writer"}
    there = w.copy(w.pay, "folder")
    assert next(kw for _m, kw in w.tgt.calls if there in json.dumps(kw, default=str))["body"] == {LIMITED: True}      # before all else
    assert w.tgt.store[there]["modifiedTime"] == w.src.store[w.pay]["modifiedTime"]
    assert w.findings() == []
    w.tgt.reset_calls()
    w.go()
    assert not w.tgt.calls_to("files.update")


@pytest.mark.parametrize("used", [False, True])
def test_closed_or_opened_later_it_follows(w, used):
    """And this is how a folder migrated open before gets closed."""
    w.go(False)
    if used:
        _signs_in(w.auth)
    assert w.opens(w.slip) == {BOB_NEW: "writer", CLIENT: "reader"}
    for on in (True, False, True):
        _limit(w.src, w.pay, on)
        w.go()
        assert w.opens(w.slip) == ({CLIENT: "reader"} if on else {BOB_NEW: "writer", CLIENT: "reader"})
        assert w.tgt.store[w.copy(w.pay, "folder")]["modifiedTime"] == w.src.store[w.pay]["modifiedTime"]
        assert w.findings() == []


def test_who_is_let_into_a_closed_folder_and_who_no_longer_is(w):
    """What the folder above gave them was all there was to see: their own share was taken for a repeat of it."""
    w.go(False)
    _signs_in(w.auth)
    _limit(w.src, w.pay)
    w.src.add_permission(w.pay, "user", "writer", email=BOB)
    w.src.remove_permission(w.pay, CLIENT)
    w.go()
    assert w.opens(w.slip) == w.opens(w.pay, "folder") == {BOB_NEW: "writer"}


def test_what_somebody_opened_or_closed_in_the_new_workspace_stays(w):
    _limit(w.src, w.pay)
    w.go(False)
    _signs_in(w.auth)
    pay, plans = (w.tgt.store[w.copy(x, "folder")] for x in (w.pay, w.plans))
    pay[LIMITED], plans[LIMITED] = False, True
    w.go()
    w.go()
    assert (pay[LIMITED], plans[LIMITED]) == (False, True)
    for on in (False, True):      # closed anew in the old one: that is a change to follow
        _limit(w.src, w.pay, on)
        w.go()
    assert (pay[LIMITED], plans[LIMITED]) == (True, True)


def test_closed_on_both_sides_and_opened_in_the_new_workspace_it_stays_open(w):
    """Bitport had closed nothing, so their opening read as an old folder just closed."""
    w.go(False)
    _signs_in(w.auth)
    pay = w.tgt.store[w.copy(w.pay, "folder")]
    pay[LIMITED] = True
    _limit(w.src, w.pay)
    w.go()
    pay[LIMITED] = False
    w.go()
    assert not pay[LIMITED]
    pay[LIMITED] = True
    _limit(w.src, w.pay, False)      # opened in the old one: theirs was closed by them
    w.go()
    assert pay[LIMITED]
    pay[LIMITED] = False
    _limit(w.src, w.pay)
    w.go()
    assert pay[LIMITED]      # closed anew


def test_a_copy_google_would_not_close_is_not_made(w, monkeypatch):
    _limit(w.src, w.pay)
    with monkeypatch.context() as m:
        _refuses(m)
        with pytest.raises(AssertionError, match="'failed': 1"):
            w.go(False)
    assert not w.tgt.by_name("pay") and w.db.get_audit(SRC_USER, w.pay, "folder")["status"] == "FAILED"
    assert w.opens(w.slip) == {CLIENT: "reader"}      # at the top of its owner's Drive until the folder is there
    w.go()
    assert w.opens(w.pay, "folder") == w.opens(w.slip) == {CLIENT: "reader"} and w.place(w.slip) == [w.copy(w.pay, "folder")]


@pytest.mark.parametrize("delta", [False, True])
def test_nothing_more_goes_into_an_open_copy_google_would_not_close(w, monkeypatch, delta):
    w.go(False)
    _limit(w.src, w.pay)
    late = w.src.add_binary("late.pdf", parent=w.pay)
    with monkeypatch.context() as m:
        _refuses(m)
        with pytest.raises(AssertionError, match="'failed': 1"):
            w.go(delta)
    assert not w.copy(late) and w.db.get_audit(SRC_USER, w.pay, "folder")["status"] == "FAILED"
    w.go(delta)
    assert w.opens(late) == w.opens(w.slip) == {CLIENT: "reader"} and w.place(late) == [w.copy(w.pay, "folder")]
    assert w.db.get_audit(SRC_USER, w.pay, "folder")["status"] == "SUCCESS"


def test_in_a_colleagues_folder_it_lets_in_nobody_from_there(w):
    """Until it is put there, a copy has the people of that folder as its own shares."""
    w.src.add_permission("carols", "user", "reader", email=BOB)
    w.tgt.add_permission("carols-copy", "user", "reader", email=BOB_NEW)
    part, alone = w.add("folder", "carols"), w.add("file", "carols")
    inside = w.src.add_binary("inside.pdf", parent=part)
    for x in (part, alone):
        _limit(w.src, x)
        w.src.add_permission(x, "user", "reader", email=CLIENT)
    for delta in (False, True):
        w.go(delta)
        assert w.opens(part, "folder") == w.opens(inside) == w.opens(alone) == {CLIENT: "reader"}
        assert w.place(part, "folder") == ["carols-copy"] and w.place(alone) == [w.tgt.root_id]
        assert w.findings() == []
    w.src.store[alone][LIMITED] = False
    w.go()
    assert w.place(alone) == ["carols-copy"]


def test_a_folder_this_person_cannot_open_leaves_no_empty_one(w):
    """Google lists nothing in it, which read as an empty folder."""
    w.src.store[w.pay]["capabilities"] = {"canListChildren": False}
    _limit(w.src, w.pay)
    w.src.store.pop(w.slip)
    w.go(False)
    assert not w.tgt.by_name("pay") and w.db.get_audit(SRC_USER, w.pay, "folder")["status"] == "SKIPPED_LIMITED"
    assert not [x for x in parity_gate.assess(w.db.conn)["differences"] if x.get("item") == w.pay]
    w.src.store[w.pay]["capabilities"] = {"canListChildren": True}      # let in later
    w.go()
    assert w.copy(w.pay, "folder")


def test_the_repairs_give_no_access_to_who_only_sees_it(w):
    w.src.add_permission(w.plans, "user", "reader", email="other@x.com")
    _limit(w.src, w.pay)
    w.go(False)
    there = w.copy(w.pay, "folder")
    assert finding_repairs._repair_grants(w.auth, w.db, w.settings, SRC_USER, TGT_USER, w.pay, there) == (0, "")
    w.tgt.remove_permission(there, CLIENT)
    assert finding_repairs._repair_grants(w.auth, w.db, w.settings, SRC_USER, TGT_USER, w.pay, there) == (1, "")
    assert w.opens(w.pay, "folder") == {CLIENT: "reader"}
    w.db.log_audit(SRC_USER, f"{w.pay}:{BOB_NEW}", "acl", "FAILED", "HTTP 500")
    assert acl_reconcile.reconcile(w.auth, w.db, w.settings)["still_failed"] == 1      # it is there, and no access


def test_the_check_names_a_copy_that_is_open_to_more_people(w):
    _limit(w.src, w.pay)
    w.go(False)
    w.tgt.store[w.copy(w.pay, "folder")][LIMITED] = False
    assert f"extra grant on the target (nobody granted it): ['user', '{BOB_NEW}', 'writer']" in w.findings()


# ------------------------------------------------------------------------------------------------------ a single closed file

@pytest.mark.parametrize("used", [False, True])
def test_a_single_closed_file_goes_into_a_closed_folder(w, used):
    """Google closed some itself and lets nobody else close one."""
    w.src.add_permission(w.open, "user", "reader", email=CLIENT)
    top = w.src.add_binary("top.pdf")
    for x in (w.open, top):
        _limit(w.src, x)
    w.go(False)
    if used:
        _signs_in(w.auth)
    box = w.place(w.open)[0]
    assert w.opens(w.open) == {CLIENT: "reader"} and w.tgt.store[box]["parents"] == [w.copy(w.plans, "folder")]
    assert w.place(top) == [w.tgt.root_id] and w.findings() == []
    another = w.src.add_binary("another.pdf", parent=w.plans)
    _limit(w.src, another)
    w.go()
    assert w.place(another) == w.place(w.open) == [box] and w.findings() == []
    _limit(w.src, w.open, False)
    w.go()
    assert w.place(w.open) == [w.copy(w.plans, "folder")] and w.opens(w.open)[BOB_NEW] == "writer" and w.findings() == []
    _limit(w.src, w.open)      # and a file migrated open before
    w.go()
    assert w.place(w.open) == [box] and w.opens(w.open) == {CLIENT: "reader"}
    w.tgt.trash(box)
    _limit(w.src, later := w.src.add_binary("later.pdf", parent=w.plans))
    w.go()
    assert w.place(later) != [box] and w.opens(later) == {}


def test_a_single_closed_file_whose_folder_is_in_the_bin(w):
    """Its closed folder was made in the binned one, where Google deletes it after 30 days."""
    w.src.add_permission(w.open, "user", "reader", email=CLIENT)
    w.go(False)
    _signs_in(w.auth)
    for x in (w.copy(w.plans, "folder"), w.copy(w.open)):      # Google bins a folder with what is in it
        w.tgt.trash(x)
    _limit(w.src, later := w.src.add_binary("later.pdf", parent=w.plans))
    _limit(w.src, w.open)
    w.go()
    assert w.place(later) == [w.tgt.root_id] and w.opens(later) == {} and not w.tgt.by_name("Limited access")


def test_a_file_copied_again_by_hand_keeps_to_its_closed_folder(w):
    """The command that tries failed files again asked Google for fewer fields than a run does."""
    _limit(w.src, w.open)
    w.src.store[w.open].update(starred=True, copyRequiresWriterPermission=True)
    w.go(False)
    w.tgt.files().delete(fileId=w.copy(w.open)).execute()
    w.db.log_audit(SRC_USER, w.open, "file", "FAILED", "HTTP 500")
    assert resolve_failures.resolve_for_user(w.auth, w.db, w.settings, SRC_USER, TGT_USER, False)["file_fixed"] == 1
    copy = w.tgt.store[w.copy(w.open)]
    assert w.opens(w.open) == {} and copy["starred"] and copy["copyRequiresWriterPermission"]


# ------------------------------------------------------------------------------------------------------------- shared drives

@pytest.fixture
def s(drive):  # noqa: F811
    """A shared drive whose folder `pay` is for the guest alone, beside its people."""
    drive.pay = drive.src.add_folder("pay", parent="old")
    drive.src.add_permission(drive.pay, "user", "commenter", email=GUEST)
    drive.slip, drive.plan = (drive.src.add_binary(f"{n}.pdf", parent=p) for n, p in (("slip", drive.pay), ("plan", "old")))
    drive.opens = lambda fid, kind="file": _opens(drive.tgt, drive.copy(fid, kind))
    drive.place = lambda fid, kind="file": drive.tgt.store[drive.copy(fid, kind)]["parents"]
    drive.check = lambda: [x for i in tenant_verify.TenantCheck(drive.auth, drive.db, drive.settings).shared_drives()["differences"] for x in i["diffs"]]
    return drive


@pytest.mark.parametrize("used", [False, True])
def test_in_a_shared_drive(s, used):
    _limit(s.src, s.pay)
    _limit(s.src, s.plan)
    s.go(False)
    if used:
        s.signs_in("alice")
    for _ in range(2):
        assert s.opens(s.pay, "folder") == s.opens(s.slip) == {GUEST: "commenter"} and s.opens(s.plan) == {} and not s.failed()
        assert s.tgt.store[s.place(s.plan)[0]]["parents"] == [s.new()] and s.check() == []
        s.go()
    _limit(s.src, s.pay, False)
    _limit(s.src, s.plan, False)
    s.go()
    assert s.opens(s.slip)[AT.format("bob")] == s.opens(s.plan)[AT.format("bob")] == "writer" and s.place(s.plan) == [s.new()]


def test_what_a_binned_closed_folder_held_stays_closed(s):
    """Something new goes to the top of the drive when its folder is in the bin: there everybody in the drive could open it."""
    _limit(s.src, s.pay)
    s.go(False)
    s.signs_in("alice")
    s.tgt.trash(s.copy(s.pay, "folder"))
    late, sub = s.src.add_binary("late.pdf", parent=s.pay), s.src.add_folder("sub", parent=s.pay)
    deep = s.src.add_binary("deep.pdf", parent=sub)
    s.go()
    for fid in (late, deep):
        assert AT.format("bob") not in s.opens(fid) and not s.tgt.store[s.place(fid)[0]].get("trashed")


def test_a_folder_of_a_shared_drive_nobody_can_open_for_bitport_is_named(s):
    s.src.store[s.pay]["capabilities"] = {"canListChildren": False}
    _limit(s.src, s.pay)
    s.src.store.pop(s.slip)
    s.go(False)
    found = [x for x in parity_gate.assess(s.db.conn)["differences"] if x.get("item") == s.pay]
    assert [(x["kind"], x["how"]) for x in found] == [("shared_drive.not_copied", "person")]


# ------------------------------------------------------------------------------------------------------------ the mirror, and

def test_the_mirror_follows_it(w):
    w.settings.migrate_chat = False
    w.go(False)
    w.db.set_identity_status(SRC_USER, "DONE")
    w.db.mark_services_done(SRC_USER, ["drive"])
    run = lambda: cycle(w.auth, w.db, w.settings)      # noqa: E731
    run()
    _limit(w.src, w.pay)
    _limit(w.src, w.open)
    late = w.src.add_folder("late", parent=w.plans)
    inside = w.src.add_binary("inside.pdf", parent=late)
    _limit(w.src, late)
    alone = w.src.add_binary("alone.pdf", parent=w.plans)
    _limit(w.src, alone)
    assert not run().get("errors")
    assert w.opens(w.slip) == {CLIENT: "reader"} and w.opens(w.open) == w.opens(late, "folder") == w.opens(inside) == w.opens(alone) == {}
    assert w.place(w.open) == w.place(alone) and w.tgt.store[w.place(alone)[0]]["parents"] == [w.copy(w.plans, "folder")]
    _limit(w.src, w.pay, False)
    _limit(w.src, w.open, False)
    run()
    assert w.opens(w.slip)[BOB_NEW] == w.opens(w.open)[BOB_NEW] == "writer" and w.place(w.open) == [w.copy(w.plans, "folder")]


def test_the_mirror_tries_again_what_google_refused(w, monkeypatch):
    w.settings.migrate_chat = False
    w.go(False)
    w.db.set_identity_status(SRC_USER, "DONE")
    w.db.mark_services_done(SRC_USER, ["drive"])
    cycle(w.auth, w.db, w.settings)
    _limit(w.src, w.pay)
    with monkeypatch.context() as m:
        _refuses(m)
        cycle(w.auth, w.db, w.settings)
    assert BOB_NEW in w.opens(w.slip)
    cycle(w.auth, w.db, w.settings)
    assert w.opens(w.slip) == {CLIENT: "reader"}


def test_a_folder_found_again_gets_its_shares(w):
    """A run stopped between making a folder and noting it: the next one took the folder for done, and nobody it was shared
    with could open it."""
    w.src.store[w.plans]["createdTime"] = "2020-01-01T00:00:00Z"
    w.go(False)
    there = w.copy(w.plans, "folder")
    w.db.forget_mapping(SRC_USER, w.plans, "folder")
    w.tgt.perms[there] = [p for p in w.tgt.perms[there] if p["role"] == "owner"]
    w.db.conn.execute("DELETE FROM audit_log WHERE item_type IN ('acl', 'folder') AND item_id LIKE ?", (f"{w.plans}%",))
    DriveMigrator(w.auth, w.db, w.settings, SRC_USER, TGT_USER,
                  DailyQuotaGuard(w.db, TGT_USER, w.settings.effective_upload_cap())).run()
    assert w.copy(w.plans, "folder") == there and w.opens(w.plans, "folder") == {BOB_NEW: "writer"}
