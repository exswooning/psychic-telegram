"""Three people in one Workspace, each seeing what they were let into. What one hands over to another after it was migrated was
taken for new by the new owner's run: a second copy came to lie beside the first, which kept the content of that day (lesson 295)."""
from types import SimpleNamespace

import pytest

import account_in_use
import client_report
import drive_engine
import finding_repairs
import main
import shared_drives
import tally
import tenant_verify
import verification_coverage
import verify_sample
from config import SHORTCUT_MIME
from db import bulk_seed_identities
from migration_checks import accounted_for, drive_decisions
from resilience import DailyQuotaGuard
from tests.conftest import SRC_USER as ANN, TGT_USER as ANN_NEW
from tests.fakes import FakeDrive, _DriveFiles

BOB, BOB_NEW, CAROL, CAROL_NEW = "bob@tenanta.com", "bob@tenantb.com", "carol@tenanta.com", "carol@tenantb.com"
LATER = "2026-12-20T00:0{}:00Z"
WORTH = ["reader", "commenter", "writer", "owner"]


def may(svc, fid):
    """What this account may do with an item, by what it was shared with and by the folders it lies in; None: it cannot open it.
    That it lies at the top of somebody's Drive opens it to nobody. A shared drive is one more place above it."""
    got = []
    for place in [fid, *svc.above(fid)]:
        f = svc.store.get(place, {})
        if any(o["emailAddress"] == svc.owner for o in f.get("owners", [])) and (place == fid or f.get("parents")):
            got.append("owner" if place == fid else "writer")
        got += ["writer" if p["role"] == "organizer" else p["role"] for p in svc.perms.get(place, [])
                if p.get("emailAddress") == svc.owner and p["role"] != "owner"]
    return max(got, key=WORTH.index, default=None)


@pytest.fixture
def office(auth, db, settings, identity, monkeypatch):
    """Ann, Bob and Carol in one old Workspace and in one new: each sees what is theirs and what they were let into, and a folder
    above it only if they may open that one too. `go` is a run of everybody's Drive."""
    bulk_seed_identities(db, [(BOB, BOB_NEW), (CAROL, CAROL_NEW)])
    settings.rewrite_drive_links, settings.source_read_only = False, True
    monkeypatch.setattr(drive_engine, "MTIME_RECHECK_ROUNDS", 1)
    monkeypatch.setattr(drive_engine, "STAGING_SETTLE_SEC", 0)
    shown, listed = FakeDrive.shown, _DriveFiles._list

    def as_seen(self, meta):
        f = shown(self, meta)
        f["capabilities"] = {**(f.get("capabilities") or {}), "canEdit": may(self, f["id"]) in ("writer", "owner")}
        return {**f, "parents": [p for p in f.get("parents") or [] if may(self, p)]}
    monkeypatch.setattr(FakeDrive, "shown", as_seen)
    monkeypatch.setattr(FakeDrive, "hidden", lambda self, fid: fid in self.store and not may(self, fid))
    monkeypatch.setattr(_DriveFiles, "_list", lambda self, *a, **kw: (r := listed(self, *a, **kw)) | {
        "files": [f for f in r["files"] if may(self.s, f["id"])]})
    sides = {"source": {}, "target": {}}
    for side, them in (("source", (ANN, BOB, CAROL)), ("target", (ANN_NEW, BOB_NEW, CAROL_NEW))):
        for who in them:
            svc = auth.source_drive(who, writable=True) if side == "source" else auth.target_drive(who)
            one = next(iter(sides[side].values()), svc)
            if svc is not one:
                root = {**svc.store[svc.root_id], "id": f"{svc.root_id}-{who}"}
                for k in ("store", "content", "exports", "perms", "comment_store", "_revisions", "_ids", "marks", "shared_drives"):
                    setattr(svc, k, getattr(one, k))
                svc.root_id = root["id"]
                svc.store[root["id"]] = root
            sides[side][who] = svc
    people = [(ANN, ANN_NEW), (BOB, BOB_NEW), (CAROL, CAROL_NEW)]
    o = SimpleNamespace(old=sides["source"], new=sides["target"], auth=auth, db=db, settings=settings, order=1, used=(), away=())

    def go(delta=True):
        for asked_once_a_run in ("_not_ended", "_our_drives"):
            db.__dict__.pop(asked_once_a_run, None)
        for who, new in people[::o.order]:
            if who in o.away:
                continue
            quota = DailyQuotaGuard(db, new, settings.effective_upload_cap())
            settings.keep_deletions = who in o.used
            out = drive_engine.DriveMigrator(auth, db, settings, who, new, quota).run(delta=delta)
            assert not out.get("failed"), out
        main._after_drive(db, auth, settings, None, False, delta)

    def hand(fid, to, by=ANN):
        """As Google does it: the item stays where it is, and who had it may go on editing it. A shortcut is open to whom its
        folder is open to, and has no shares of its own."""
        store, perms = o.old[ANN].store, o.old[ANN].perms
        store[fid]["owners"] = [{"emailAddress": to}]
        perms[fid] = [p for p in perms[fid] if p.get("emailAddress") not in (to, by)] + [
            {"id": "o", "type": "user", "role": "owner", "emailAddress": to}] + [
            {"id": "w", "type": "user", "role": "writer", "emailAddress": by}] * ("shortcutDetails" not in store[fid])

    def transfer(by, to, shortcuts=True):
        """As an administrator does it, with everything of one person: what lay in their My Drive goes into a new folder in the
        new owner's; what lies in somebody else's folder stays there, and where the new owner may not open that one, the new
        folder has a shortcut to it. What is in the bin stays whose it is."""
        svc, his = o.old[by], o.old[to]
        mine = [i for i, f in svc.store.items() if f["owners"] == [{"emailAddress": by}] and i != svc.root_id and not svc.binned(i)
                and (shortcuts or "shortcutDetails" not in f)]
        box = his.add_folder(by)
        for i in mine:
            hand(i, to, by)
            if svc.store[i]["parents"] == [svc.root_id]:
                svc.move(i, box)
        for i in mine:
            if "shortcutDetails" not in svc.store[i] and not may(his, svc.store[i]["parents"][0]):
                his.add_shortcut(svc.store[i]["name"], i, parent=box)
        return box
    o.go, o.hand, o.transfer = go, hand, transfer
    o.copies = lambda name: [f for f in o.new[ANN_NEW].store.values() if f["name"] == name]
    o.place = lambda f: [o.new[ANN_NEW].store[p]["name"] for p in f["parents"]]

    def check(who, new):
        v = verify_sample.Verifier(auth, db, settings, who, new)
        res = v.drive()
        verification_coverage.drive(v, res)      # as verify_sample.run does
        return res
    o.check = check
    return o


def clean(o, left_out=()):
    """Neither the check nor the count finds anything to say of any of the three, and what a run left out is a decision."""
    for who, new in ((ANN, ANN_NEW), (BOB, BOB_NEW), (CAROL, CAROL_NEW)):
        res = o.check(who, new)
        decided = drive_decisions(o.db, who)
        said = {k: res[k] for k in ("differences", "missing", "extras", "duplicates", "errors", "unverified") if res[k]}
        assert not said, f"{who}: {said}"
        assert [i["id"] for i in res["notCopied"] if not accounted_for(*decided.get(i["id"], (None, None)))] == [], (who, res["notCopied"])
        assert not res.get("carriedIn") and not res.get("not_owner"), (who, res)
        count = tally.tally_user(o.auth, o.settings, o.db, who, new)
        assert count["countParity"] in (1.0, None) and not any(x["surplus"] for x in count["services"].values()), (who, count["services"])
    assert sorted(r[0] for r in o.db.conn.execute("SELECT item_id FROM audit_log WHERE status='SKIPPED_WITH_A_COLLEAGUE'")) == sorted(left_out)


@pytest.mark.parametrize("order", [1, -1], ids=["Ann first", "Bob first"])
@pytest.mark.parametrize("shown", [True, False], ids=["Bob sees the folder", "Bob sees the file alone"])
def test_its_one_copy_goes_on_and_the_new_owner_may_edit_it(office, shown, order):
    o = office
    o.order, old = order, o.old[ANN]
    box = old.add_folder("plans")
    fid = old.add_binary("plan.pdf", parent=box, data=b"one")
    if shown:
        old.add_permission(box, "user", "reader", email=BOB)
    o.go(False)
    o.hand(fid, BOB)
    old.touch(fid, LATER.format(1), b"two", by=BOB)
    o.go()
    o.go()
    (copy,) = o.copies("plan.pdf")
    assert o.new[ANN_NEW].content[copy["id"]] == b"two" and o.place(copy) == ["plans"]
    assert may(o.new[BOB_NEW], copy["id"]) == "writer" and may(o.new[ANN_NEW], copy["id"]) == "owner"
    clean(o, [fid])


@pytest.mark.parametrize("used", [(), (ANN,), (BOB,)], ids=["nobody works there", "Ann works there", "Bob works there"])
def test_its_changes_on_the_old_side_are_followed_wherever_it_lies(office, used):
    """Renamed, moved about by Ann, who may still edit it, shared and shared no more."""
    o = office
    old = o.old[ANN]
    box, other = old.add_folder("plans"), old.add_folder("final")
    fid = old.add_binary("plan.pdf", parent=box, data=b"one")
    o.go(False)
    o.used = used
    o.hand(fid, BOB)
    old.rename(fid, "agreed.pdf")
    old.move(fid, other)
    old.add_permission(fid, "user", "reader", email=CAROL)
    old.touch(fid, LATER.format(1), b"two", by=BOB)
    o.go()
    (copy,) = o.copies("agreed.pdf")
    assert not o.copies("plan.pdf") and o.place(copy) == ["final"] and may(o.new[CAROL_NEW], copy["id"]) == "reader"
    assert o.new[ANN_NEW].content[copy["id"]] == b"two"
    old.remove_permission(fid, CAROL)
    old.move(fid, old.root_id)
    o.go()
    (copy,) = o.copies("agreed.pdf")
    assert o.place(copy) == ["My Drive"] and may(o.new[CAROL_NEW], copy["id"]) is None and may(o.new[BOB_NEW], copy["id"]) == "writer"
    clean(o, [fid])


def test_one_that_lies_in_a_third_persons_folder_stays_one(office):
    o = office
    box = o.old[CAROL].add_folder("team")
    o.old[CAROL].add_permission(box, "user", "writer", email=ANN)
    o.old[CAROL].add_permission(box, "user", "writer", email=BOB)
    fid = o.old[ANN].add_binary("plan.pdf", parent=box, data=b"one")
    o.go(False)
    o.go()
    o.hand(fid, BOB)
    o.old[BOB].touch(fid, LATER.format(1), b"two", by=BOB)
    o.go()
    (copy,) = o.copies("plan.pdf")
    assert o.place(copy) == ["team"] and o.new[ANN_NEW].content[copy["id"]] == b"two"
    clean(o, [fid])


def test_a_folder_handed_over_stays_one_folder(office):
    """Google hands over the folder alone: what lies in it stays whose it was."""
    o = office
    box = o.old[ANN].add_folder("plans")
    sub = o.old[ANN].add_folder("old plans", parent=box)
    o.old[ANN].add_binary("plan.pdf", parent=box)
    o.go(False)
    for x in (box, sub):
        o.hand(x, BOB)
    o.old[BOB].add_binary("bobs.pdf", parent=box)
    o.old[BOB].add_binary("deep.pdf", parent=sub)
    o.old[ANN].rename(box, "our plans")
    o.go()
    o.go()
    (inner,) = o.copies("old plans")
    assert len(o.copies("our plans")) == 1 and not o.copies("plans") and o.place(inner) == ["our plans"]
    assert {n: o.place(*o.copies(n)) for n in ("plan.pdf", "bobs.pdf", "deep.pdf")} == {
        "plan.pdf": ["our plans"], "bobs.pdf": ["our plans"], "deep.pdf": ["old plans"]}
    assert o.copies("plan.pdf")[0]["owners"] == [{"emailAddress": ANN_NEW}] and o.copies("bobs.pdf")[0]["owners"] == [{"emailAddress": BOB_NEW}]
    clean(o, [box, sub])


def test_a_folder_taken_into_his_own_drive_arrives_whole(office):
    """Bob may not open her copy's folder from outside it: what others keep in the folder came to lie where he could not see it."""
    o = office
    box = o.old[ANN].add_folder("plans")
    sub = o.old[ANN].add_folder("old plans", parent=box)
    o.old[ANN].add_permission(box, "user", "writer", email=CAROL)
    o.old[ANN].add_binary("plan.pdf", parent=box)
    o.old[ANN].add_binary("deep.pdf", parent=sub)
    o.old[CAROL].add_binary("carols.pdf", parent=box)
    o.go(False)
    o.hand(box, BOB)
    o.old[BOB].move(box, o.old[BOB].root_id)
    o.old[BOB].add_binary("bobs.pdf", parent=box)
    o.go()
    o.go()
    his = next(f for f in o.copies("plans") if f["owners"] == [{"emailAddress": BOB_NEW}])
    assert o.db.target_for_source_id(box) == his["id"] and len(o.copies("plans")) == 2      # hers stays, empty and named
    inside = sorted(f["name"] for f in o.new[ANN_NEW].store.values() if his["id"] in f["parents"])
    assert inside == ["bobs.pdf", "carols.pdf", "old plans", "plan.pdf"] and o.place(*o.copies("deep.pdf")) == ["old plans"]
    assert {may(o.new[w], o.copies("plan.pdf")[0]["id"]) for w in (BOB_NEW, CAROL_NEW)} == {"writer"}
    clean(o)


@pytest.mark.parametrize("box_too", [True, False], ids=["the folder and the file", "the file alone"])
def test_what_lies_in_it_and_was_handed_over_too_comes_along(office, box_too):
    o = office
    box = o.old[ANN].add_folder("plans")
    fid = o.old[ANN].add_binary("plan.pdf", parent=box, data=b"one")
    o.go(False)
    for x in (box, fid) if box_too else (fid,):
        o.hand(x, BOB)
    o.go()
    assert len(o.copies("plan.pdf")) == 1
    clean(o, [box, fid] if box_too else [fid])
    if not box_too:
        o.hand(box, BOB)
    o.old[BOB].move(box, o.old[BOB].root_id)      # Ann may still edit both, and yet neither is in her Drive any more
    o.old[BOB].touch(fid, LATER.format(1), b"two", by=BOB)
    o.go()
    o.go()
    his = [f for f in o.copies("plan.pdf") if f["owners"] == [{"emailAddress": BOB_NEW}]]
    assert [o.new[BOB_NEW].content[f["id"]] for f in his] == [b"two"] and o.place(his[0]) == ["plans"]
    assert his[0]["parents"] == [o.db.target_for_source_id(box)] and len(o.copies("plan.pdf")) == len(o.copies("plans")) == 2
    clean(o)


@pytest.mark.parametrize("when", ["there all along", "put there by him"])
def test_one_in_a_team_folder_of_his_stays_one(office, when):
    o = office
    team = o.old[BOB].add_folder("team")
    o.old[BOB].add_permission(team, "user", "writer", email=ANN)
    o.old[BOB].add_permission(team, "user", "reader", email=CAROL)
    fid = o.old[ANN].add_binary("plan.pdf", parent=team if when == "there all along" else None, data=b"one")
    o.go(False)
    o.hand(fid, BOB)
    if when != "there all along":
        o.old[BOB].move(fid, team)
    o.old[BOB].touch(fid, LATER.format(1), b"two", by=BOB)
    o.go()
    o.go()
    (copy,) = o.copies("plan.pdf")
    assert o.place(copy) == ["team"] and o.new[ANN_NEW].content[copy["id"]] == b"two" and may(o.new[CAROL_NEW], copy["id"]) == "reader"
    clean(o, [fid])


def test_everything_an_administrator_transfers_is_his(office):
    """The Admin console puts it in a new folder in the new owner's Drive, with edit access for who had it."""
    o = office
    box = o.old[ANN].add_folder("plans")
    fid, loose = o.old[ANN].add_binary("plan.pdf", parent=box, data=b"one"), o.old[ANN].add_binary("loose.pdf")
    short = o.old[ANN].add_shortcut("to the plan", fid, parent=box)
    o.go(False)
    for x in (box, fid, loose, short):
        o.hand(x, BOB)
    moved = o.old[BOB].add_folder("ann@tenanta.com")
    for x in (box, loose):
        o.old[BOB].move(x, moved)
    o.old[BOB].touch(fid, LATER.format(1), b"two", by=BOB)
    o.go()
    o.go()
    his = {f["name"]: f for f in o.new[BOB_NEW].store.values() if f["owners"] == [{"emailAddress": BOB_NEW}] and f["parents"]}
    assert {n: o.place(f) for n, f in his.items()} == {
        "ann@tenanta.com": ["My Drive"], "plans": ["ann@tenanta.com"], "loose.pdf": ["ann@tenanta.com"], "plan.pdf": ["plans"],
        "to the plan": ["plans"]}
    assert his["to the plan"]["shortcutDetails"]["targetId"] == his["plan.pdf"]["id"]
    assert o.new[BOB_NEW].content[his["plan.pdf"]["id"]] == b"two"
    clean(o)


@pytest.mark.parametrize("order", [1, -1], ids=["Ann first", "Bob first"])
def test_a_shortcut_stays_one(office, order):
    """Nothing of one can be changed: its new owner gets their own, and the first goes."""
    o = office
    o.order, team = order, o.old[CAROL].add_folder("team")
    for who in (ANN, BOB):
        o.old[CAROL].add_permission(team, "user", "writer", email=who)
    short = o.old[ANN].add_shortcut("to the plan", o.old[CAROL].add_binary("plan.pdf", parent=team), parent=team)
    o.go(False)
    o.go()
    o.hand(short, BOB)
    o.go()
    (first, his) = sorted(o.copies("to the plan"), key=lambda f: not f["trashed"])
    assert first["trashed"] and not his["trashed"] and his["owners"] == [{"emailAddress": BOB_NEW}] and o.place(his) == ["team"]
    clean(o)


def _moved_to_his_own(o, fid):
    o.old[BOB].move(fid, o.old[BOB].add_folder("bobs"))


def _taken_from_her(o, fid):
    o.old[BOB].remove_permission(fid, ANN)
    o.old[BOB].move(fid, o.old[BOB].root_id)


def _she_left(o, fid):
    o.db.conn.execute("UPDATE identity_map SET entity_type='left' WHERE source_email=?", (ANN,))


def _her_copy_deleted(o, fid):
    o.new[ANN_NEW].trash(o.db.get_target_id(ANN, fid, "file"))


@pytest.mark.parametrize("since", [_moved_to_his_own, _taken_from_her, _she_left, _her_copy_deleted])
def test_the_new_owner_gets_his_own_where_hers_does_not_go_on(office, since):
    o = office
    fid = o.old[ANN].add_binary("plan.pdf", parent=o.old[ANN].add_folder("plans"), data=b"one")
    o.go(False)
    o.hand(fid, BOB)
    o.go()
    assert len(o.copies("plan.pdf")) == 1
    since(o, fid)
    o.old[BOB].touch(fid, LATER.format(1), b"two", by=BOB)
    for _ in range(2):
        o.go()
        files = [f for f in o.copies("plan.pdf") if f["mimeType"] != SHORTCUT_MIME]      # her folder may have one to his
        assert [o.new[BOB_NEW].content.get(f["id"]) for f in files if f["owners"] == [{"emailAddress": BOB_NEW}]] == [b"two"] and len(files) == 2
    if since is not _she_left:      # she is in no check then
        clean(o)


def test_handed_back_it_goes_on_as_hers(office):
    o = office
    fid = o.old[ANN].add_binary("plan.pdf", data=b"one")
    o.go(False)
    o.hand(fid, BOB)
    o.go()
    o.hand(fid, ANN, by=BOB)
    o.old[ANN].touch(fid, LATER.format(1), b"two")
    o.go()
    (copy,) = o.copies("plan.pdf")
    assert o.new[ANN_NEW].content[copy["id"]] == b"two" and may(o.new[BOB_NEW], copy["id"]) == "writer"
    clean(o)


@pytest.mark.parametrize("order", [1, -1], ids=["Ann first", "Bob first"])
def test_handed_back_after_he_had_his_own(office, order):
    """Hers is the current one again, and what she wrote in it in her new account meanwhile is still known as hers."""
    o = office
    o.order, fid = order, o.old[ANN].add_binary("plan.pdf", data=b"one")
    o.go(False)
    (hers,) = [f["id"] for f in o.copies("plan.pdf")]
    wrote = account_in_use.last_write(o.db, ANN, fid)
    o.hand(fid, BOB)
    _moved_to_his_own(o, fid)
    o.go()
    his = o.db.target_for_source_id(fid)
    assert his != hers
    o.hand(fid, ANN, by=BOB)
    o.old[ANN].move(fid, o.old[ANN].root_id)
    o.go()
    o.go()
    assert o.db.target_for_source_id(fid) == hers and account_in_use.last_write(o.db, ANN, fid) == wrote
    o.old[ANN].touch(fid, LATER.format(2), b"two")
    o.go()
    assert o.new[ANN_NEW].content[hers] == b"two" and len(o.copies("plan.pdf")) == 2
    clean(o)


def test_what_an_earlier_version_brought_twice_is_told_apart(office, monkeypatch):
    o = office
    fid = o.old[ANN].add_binary("plan.pdf", data=b"one")
    o.go(False)
    o.hand(fid, BOB)
    with monkeypatch.context() as m:
        m.setattr(drive_engine.DriveMigrator, "_left_with_a_colleague", lambda *_: False)
        m.setattr(drive_engine.DriveMigrator, "_follow_handed_over", lambda *_: None)
        o.go()
    o.old[ANN].touch(fid, LATER.format(1), b"two", by=BOB)
    o.go()
    o.go()
    assert {f["owners"][0]["emailAddress"]: o.new[BOB_NEW].content[f["id"]] for f in o.copies("plan.pdf")} == {
        ANN_NEW: b"one", BOB_NEW: b"two"}
    clean(o)


def test_where_nobody_can_ask_as_her_it_stays_as_it_was_decided(office, monkeypatch):
    """Her sign-in has ended, say. What was handed over before goes on as it is, and what she hands over now he gets himself."""
    o = office
    before, now = o.old[ANN].add_binary("before.pdf"), o.old[ANN].add_binary("now.pdf")
    o.go(False)
    o.hand(before, BOB)
    o.go()
    o.hand(now, BOB)
    o.away, old = (ANN,), o.auth.source_drive

    def ended(who, *a, **kw):
        if who == ANN:
            raise PermissionError("she has to open her sign-in link again")
        return old(who, *a, **kw)
    monkeypatch.setattr(o.auth, "source_drive", ended)
    o.go()
    o.go()
    assert len(o.copies("before.pdf")) == 1 and len(o.copies("now.pdf")) == 2


def test_one_that_cannot_be_read_just_now_ends_nobodys_run(office, monkeypatch):
    o = office
    fid = o.old[ANN].add_binary("plan.pdf", data=b"one")
    o.go(False)
    o.hand(fid, BOB)
    o.old[ANN].touch(fid, LATER.format(1), b"two", by=BOB)
    later = o.old[CAROL].add_binary("later.pdf")
    o.old[CAROL].add_permission(later, "user", "reader", email=ANN)

    def fails(*_):
        raise RuntimeError("Google answered 500")
    with monkeypatch.context() as m:
        m.setattr(drive_engine.DriveMigrator, "_goes_on", fails)
        o.away = (BOB,)
        o.go()
    o.away = ()
    assert len(o.copies("later.pdf")) == 1
    o.go()
    (copy,) = o.copies("plan.pdf")
    assert o.new[ANN_NEW].content[copy["id"]] == b"two"
    clean(o, [fid])


def test_the_clients_report_names_both_kinds(office):
    o = office
    stays, moved = o.old[ANN].add_binary("stays.pdf"), o.old[ANN].add_binary("moved.pdf")
    o.go(False)
    for x in (stays, moved):
        o.hand(x, BOB)
    _moved_to_his_own(o, moved)
    o.go()
    got = client_report.collect(o.db.conn, "tenantb.com")
    hers = next(f["id"] for f in o.copies("moved.pdf") if f["owners"] == [{"emailAddress": ANN_NEW}])
    assert {(r[0], r[1], r[4].split("=")[-1]) for r in got["handed_over"]} == {
        (BOB_NEW, "stays.pdf", o.copies("stays.pdf")[0]["id"]), (ANN_NEW, "moved.pdf", hers)}
    assert not got["not_copied"] and not got["dups"]


def test_somebody_who_keeps_nothing_of_their_own_is_checked_too(office):
    """Let into a colleague's folder, they had "content but no mapping": no migration with such a person was ever complete (296)."""
    o = office
    box = o.old[ANN].add_folder("plans")
    o.old[ANN].add_binary("plan.pdf", parent=box)
    o.old[ANN].add_permission(box, "user", "reader", email=BOB)
    o.go(False)
    fid = o.old[CAROL].add_binary("quote.pdf")      # an outsider's, which the new account opens where it is
    for side, who in (("old", CAROL), ("new", CAROL_NEW)):
        getattr(o, side)[who].store[fid] = {**o.old[CAROL].store[fid], "owners": [{"emailAddress": "client@partner.com"}], "parents": []}
        getattr(o, side)[who].add_permission(fid, "user", "writer", email=who)
    o.db.log_audit(CAROL, fid, "outsider_access", "GRANTED", "{}")
    report = verify_sample.run(o.auth, o.db, o.settings, [ANN, BOB, CAROL], ("drive",), progress=lambda *_: None)
    assert report["verdict"] == "IDENTICAL", report["reasons"]


# ------------------------------------------- an item in a folder that its owner may not open (lesson 299), and the check

def _team(o, **may_do):
    """Carol's team folder, and what each of the others may do in it."""
    team = o.old[CAROL].add_folder("team")
    for who, role in may_do.items():
        o.old[CAROL].add_permission(team, "user", role, email={"ann": ANN, "bob": BOB}[who])
    return team


def _signs(o, team):
    """What the new team folder shows by a shortcut of Bitport's, by the id each points at."""
    return [f["shortcutDetails"]["targetId"] for f in o.new[ANN_NEW].store.values()
            if f["parents"] == [o.db.target_for_source_id(team)] and f["id"] in o.db.own_shortcuts() and not f["trashed"]]


@pytest.mark.parametrize("kind", ["file", "folder"])
def test_what_lies_in_a_folder_its_owner_may_not_open_is_still_in_it(office, kind):
    """Ann left the team before the migration and her file stayed. Google tells her that it lies in no folder: its copy was in
    none either, the team's folder no longer had it, and nobody in the team could open it."""
    o = office
    team = _team(o, bob="writer")
    sid = o.old[ANN].add_binary("plan.pdf", parent=team) if kind == "file" else o.old[ANN].add_folder("plans", team)
    for delta in (False, True, True):
        o.go(delta)
    copy = o.db.target_for_source_id(sid)
    assert o.place(o.new[ANN_NEW].store[copy]) == ["My Drive"] and _signs(o, team) == [copy]
    assert [may(o.new[w], copy) for w in (ANN_NEW, BOB_NEW, CAROL_NEW)] == ["owner", "writer", "writer"]
    clean(o)
    o.old[CAROL].add_permission(team, "user", "writer", email=ANN)      # back in the team
    o.go()
    assert o.place(o.new[ANN_NEW].store[copy]) == ["team"] and _signs(o, team) == []
    clean(o)


def test_who_leaves_a_team_keeps_what_they_have_in_its_folder(office):
    """The check named it "mapped parent folder IDs differ" for good."""
    o = office
    team = _team(o, ann="writer", bob="reader")
    fid = o.old[ANN].add_binary("plan.pdf", parent=team, data=b"one")
    o.go(False)
    o.go()
    o.old[CAROL].remove_permission(team, ANN)
    o.old[ANN].touch(fid, LATER.format(1), b"two")
    o.go()
    (copy,) = o.copies("plan.pdf")
    assert o.place(copy) == ["team"] and o.new[ANN_NEW].content[copy["id"]] == b"two" and not _signs(o, team)
    assert may(o.new[BOB_NEW], copy["id"]) == "reader"
    clean(o)


def test_a_sign_they_binned_is_not_made_again_and_one_they_filed_stays(office):
    o = office
    team = _team(o)
    gone, filed = (o.old[ANN].add_binary(n, parent=team) for n in ("gone.pdf", "filed.pdf"))
    o.go(False)
    o.go()
    sign = {f["name"]: f["id"] for f in o.new[CAROL_NEW].store.values() if f["id"] in o.db.own_shortcuts()}
    o.new[CAROL_NEW].trash(sign["gone.pdf"])
    theirs = o.new[CAROL_NEW].add_folder("theirs")
    o.new[CAROL_NEW].move(sign["filed.pdf"], theirs)
    o.go()
    assert len(o.copies("gone.pdf")) == len(o.copies("filed.pdf")) == 2
    for x in (gone, filed):      # neither lies in the team's folder any more
        o.old[ANN].move(x, o.old[ANN].root_id)
    o.go()
    assert o.new[CAROL_NEW].store[sign["filed.pdf"]]["parents"] == [theirs] and not o.new[CAROL_NEW].store[sign["filed.pdf"]]["trashed"]


def test_an_administrators_transfer_may_leave_it_in_a_folder_the_new_owner_cannot_open(office):
    """Google leaves it there and gives the new owner a shortcut to it."""
    o = office
    team = _team(o, ann="writer")
    fid = o.old[ANN].add_binary("plan.pdf", parent=team, data=b"one")
    short = o.old[ANN].add_shortcut("to the plan", fid, parent=team)
    o.go(False)
    o.go()
    o.transfer(ANN, BOB)
    o.old[BOB].touch(fid, LATER.format(1), b"two", by=BOB)
    o.go()
    o.go()
    copy = o.db.target_for_source_id(fid)      # Ann may still write in the team's folder: hers goes on
    assert o.new[ANN_NEW].store[copy]["owners"] == [{"emailAddress": ANN_NEW}] and o.new[ANN_NEW].content[copy] == b"two"
    assert may(o.new[BOB_NEW], copy) == "writer" and o.place(o.new[ANN_NEW].store[copy]) == ["team"]
    assert _signs(o, team) == [copy]      # the like of the shortcut that is his by now, and that he cannot put there
    his = o.new[BOB_NEW].store[o.db.target_for_source_id(short)]
    assert his["owners"] == [{"emailAddress": BOB_NEW}] and his["shortcutDetails"]["targetId"] == copy
    clean(o, [fid])


def test_a_folder_she_put_into_the_one_it_held_before(office):
    """Her run tried to put the outer folder into its own inner one: his by now, whose own copy came only later in the pass."""
    o = office
    outer = o.old[ANN].add_folder("outer")
    inner = o.old[ANN].add_folder("inner", outer)
    o.go(False)
    o.hand(inner, BOB)
    o.old[BOB].move(inner, o.old[BOB].root_id)
    o.old[ANN].move(outer, inner)
    o.go()      # fails nowhere
    o.go()
    his = o.db.target_for_source_id(inner)
    assert o.new[BOB_NEW].store[his]["owners"] == [{"emailAddress": BOB_NEW}]
    assert o.new[ANN_NEW].store[o.db.target_for_source_id(outer)]["parents"] == [his]
    clean(o)


def _carols_shortcut(o):
    """To Ann's file, which Bob has in his own Drive since; (it, the one made for it at first, where it lies there)."""
    fid = o.old[ANN].add_binary("plan.pdf", data=b"one")
    o.old[ANN].add_permission(fid, "user", "reader", email=CAROL)
    short = o.old[CAROL].add_shortcut("to the plan", fid, o.old[CAROL].add_folder("box"))
    o.go(False)
    o.go()
    o.hand(fid, BOB)
    _moved_to_his_own(o, fid)
    first = o.db.target_for_source_id(short)
    return fid, short, first, o.new[CAROL_NEW].store[first]["parents"]


@pytest.mark.parametrize("by", ["catch-up", "repair"])
@pytest.mark.parametrize("order", [1, -1], ids=["Carol last", "Carol first"])
def test_a_shortcut_to_it_is_made_anew(office, order, by):
    """It opened the copy of the day it was handed over. What a shortcut points at cannot be changed. Carol's pass came before
    Bob had his copy: the next one does it, or after the last one of all the repair."""
    o = office
    fid, short, first, box = _carols_shortcut(o)
    o.order = order
    o.go()
    found = o.check(CAROL, CAROL_NEW)
    assert [d["diffs"] for d in found["differences"]] == ([] if order == 1 else [["shortcut target differs"]])
    if by == "repair":
        assert finding_repairs.recopy_missing_drive(o.auth, o.db, o.settings, CAROL, found, apply=True)["errors"] == []
    else:
        o.go()
    now = o.new[CAROL_NEW].store[o.db.target_for_source_id(short)]
    assert now["shortcutDetails"]["targetId"] == o.db.target_for_source_id(fid) and now["parents"] == box
    assert may(o.new[CAROL_NEW], now["shortcutDetails"]["targetId"]) == "reader" and o.new[CAROL_NEW].store[first]["trashed"]
    o.go()
    assert o.db.target_for_source_id(short) == now["id"]
    clean(o)


def test_what_carol_did_with_hers_there_stays(office):
    """One she binned is not made again, and one she put elsewhere stays beside the new one."""
    o = office
    fid, short, first, box = _carols_shortcut(o)
    o.used = (CAROL,)
    o.new[CAROL_NEW].trash(first)
    o.go()
    assert o.db.target_for_source_id(short) == first and len(o.copies("to the plan")) == 1
    o.new[CAROL_NEW].store[first]["trashed"] = False
    o.new[CAROL_NEW].move(first, o.new[CAROL_NEW].root_id)
    o.go()
    now = o.new[CAROL_NEW].store[o.db.target_for_source_id(short)]
    assert now["id"] != first and now["parents"] == box and not o.new[CAROL_NEW].store[first]["trashed"]


def test_a_shortcut_in_a_shared_drive_is_made_anew_too(office, monkeypatch):
    """Whoever opened it there read the plan of the day Ann handed it over. Neither check said so: on the administrator's own
    records Ann's copy was the only one."""
    o = office
    monkeypatch.setattr(shared_drives, "time", SimpleNamespace(sleep=lambda *_: None))
    o.settings.source_admin, o.settings.target_admin = ANN, ANN_NEW
    old = o.old[ANN]
    old.shared_drives["drive"] = {"id": "drive", "name": "Finance"}
    for who, role in ((ANN, "organizer"), (BOB, "writer"), (CAROL, "reader")):
        old.add_permission("drive", "user", role, email=who)
    fid = old.add_binary("plan.pdf", data=b"one")
    short = old.add_shortcut("to the plan", fid, "drive")
    old.store[short].update(owners=[], driveId="drive")
    o.go(False)
    first, whole = o.db.target_for_source_id(short), tenant_verify.TenantCheck(o.auth, o.db, o.settings).shared_drives
    assert whole()["differences"] == [] and o.place(o.new[ANN_NEW].store[o.db.target_for_source_id(fid)]) == ["My Drive"]
    o.hand(fid, BOB)
    _moved_to_his_own(o, fid)
    with monkeypatch.context() as m:
        m.setattr(drive_engine.DriveMigrator, "_opens_an_outdated_copy", lambda *_: False)      # as it was
        o.go()
        assert [d["diffs"] for d in whole()["differences"]] == [["to the plan: shortcut target differs"]]
    o.go()
    now = o.new[ANN_NEW].store[o.db.target_for_source_id(short)]
    assert now["shortcutDetails"]["targetId"] == o.db.target_for_source_id(fid) and now["parents"] == o.new[ANN_NEW].store[first]["parents"]
    assert o.new[ANN_NEW].store[first]["trashed"] and whole()["differences"] == []
    o.go()
    assert o.db.target_for_source_id(short) == now["id"]
    clean(o)


@pytest.mark.parametrize("copy_too", [False, True])
def test_what_was_changed_and_then_binned_is_nothing_to_compare(office, copy_too):
    """No catch-up and no repair touches what is in the bin: it was named as different for good."""
    o = office
    fid = o.old[ANN].add_binary("plan.pdf", data=b"one")
    o.old[ANN].add_binary("other.pdf")
    o.go(False)
    o.old[ANN].touch(fid, LATER.format(1), b"two")
    o.old[ANN].trash(fid)
    if copy_too:
        o.new[ANN_NEW].trash(o.db.target_for_source_id(fid))
    o.go()
    res = o.check(ANN, ANN_NEW)
    assert (res["differences"], res["missing"], res.get("goneFromSource")) == ([], [], None if copy_too else 1)


def test_a_folder_elsewhere_is_named_once_and_not_with_all_that_lies_in_it(office):
    o = office
    box = o.old[ANN].add_folder("plans")
    sub = o.old[ANN].add_folder("old plans", box)
    o.old[ANN].add_binary("deep.pdf", parent=sub)
    o.go(False)
    o.new[ANN_NEW].move(o.db.target_for_source_id(box), o.new[ANN_NEW].add_folder("archive"))
    assert {d["item"] for d in o.check(ANN, ANN_NEW)["differences"]} == {"plans"}


def test_who_has_no_account_there_is_not_missed_on_everything_in_the_folder(office):
    """Since lesson 249 the record is the folder's alone, and every file in it read "grant missing" (297)."""
    o = office
    box = o.old[ANN].add_folder("plans")
    o.old[ANN].add_binary("deep.pdf", parent=o.old[ANN].add_folder("old plans", box))
    o.old[ANN].add_permission(box, "user", "writer", email="dan@tenanta.com")
    for delta in (False, True):
        o.go(delta)
        res = o.check(ANN, ANN_NEW)
        assert res["differences"] == [] and res["sharing"]["notReproduced"] == 3 and res["checked"] == res["identical"] == 3
