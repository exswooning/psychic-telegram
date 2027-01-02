"""What a person keeps in somebody else's folder (lesson 254). No walk from their own My Drive reaches it: the first run swept
it up, and no catch-up looked there again."""
import pytest

import drive_engine
import finding_repairs
import main
import repair
import verification_coverage
import verify_sample
from db import bulk_seed_identities
from tests.conftest import SRC_USER, TGT_USER
from tests.fakes import FOLDER_MIME, _DriveFiles, http_error
from tests.test_account_in_use import _signs_in
from tests.test_catch_up_both_sides import CLIENT, OLD, _says, d  # noqa: F401

CAROL, CAROL_NEW = "carol@tenanta.com", "carol@tenantb.com"


def _folder(side, fid, who):
    side.store[fid] = {"id": fid, "name": fid.removesuffix("-copy"), "mimeType": FOLDER_MIME, "parents": [], "trashed": False,
                       "modifiedTime": "2024-01-01T00:00:00Z", "owners": [{"emailAddress": who}]}


@pytest.fixture
def c(d):  # noqa: F811
    """`d` beside a colleague whose own run brought their two folders. `go` does what a run does with one person's Drive."""
    bulk_seed_identities(d.db, [(CAROL, CAROL_NEW)])
    for name in ("carols", "other"):
        _folder(d.src, name, CAROL)
        _folder(d.tgt, f"{name}-copy", CAROL_NEW)
        d.db.record_mapping(CAROL, name, f"{name}-copy", "folder", source_name=name)
    for k in ("store", "perms", "content", "_ids"):      # one new Workspace, seen by both
        setattr(d.auth.target_drive(CAROL_NEW), k, getattr(d.tgt, k))
    drive = d.go

    def go(delta=True):
        d.db.__dict__.pop("_not_ended", None)      # asked once a run
        drive(delta)
        main._after_drive(d.db, d.auth, d.settings, None, False, delta)
    d.go, d.place = go, lambda sid, kind="file": d.tgt.store[d.copy(sid, kind)]["parents"]
    d.add = lambda kind, parent: {"file": lambda: d.src.add_binary("mine.pdf", parent=parent, data=b"one"),
                                  "folder": lambda: d.src.add_folder("mine", parent=parent),
                                  "shortcut": lambda: d.src.add_shortcut("mine", d.src.add_binary("plan.pdf"), parent=parent)}[kind]()
    d.waits = lambda sid: (d.db.get_audit(SRC_USER, sid, "placement") or {"status": None})["status"]
    return d


@pytest.mark.parametrize("used", [False, True])
def test_work_in_a_colleagues_folder_is_followed(c, used):
    """An edit, a new file, a new name, a share: all of it stayed behind, and the check said the next catch-up brings it."""
    fid, part = c.add("file", "carols"), c.src.add_folder("my part", parent="carols")
    inside = c.src.add_binary("inside.pdf", parent=part, data=b"one")
    c.go(False)
    assert c.place(fid) == c.place(part, "folder") == ["carols-copy"] and c.place(inside) == [c.copy(part, "folder")]
    if used:
        _signs_in(c.auth)
    for x in (fid, inside):
        c.src.touch(x, OLD.format(1), b"two")
    c.src.rename(part, "our part")
    c.src.add_permission(fid, "user", "reader", email=CLIENT)
    c.src.comment_on(inside, "look here", OLD.format(2))
    later, deep = (c.src.add_binary(f"{p}.pdf", parent=p, mtime=OLD.format(1)) for p in ("carols", part))
    c.go()
    assert [c.tgt.content[c.copy(x)] for x in (fid, inside)] == [b"two", b"two"]
    assert c.tgt.store[c.copy(part, "folder")]["name"] == "our part" and c.shares(c.copy(fid)) == {CLIENT: "reader", CAROL_NEW: "writer"}
    assert _says(c.tgt, c.copy(inside)) == [("look here", [])]
    assert c.place(fid) == c.place(later) == ["carols-copy"] and c.place(deep) == [c.copy(part, "folder")]
    held = sorted(c.tgt.store)
    c.go()
    assert sorted(c.tgt.store) == held


def test_a_shortcut_in_a_colleagues_folder_is_migrated(c):
    """It was left out in every run, without a word: the sweep asked for files and folders only."""
    first = c.add("shortcut", "carols")
    c.go(False)
    later = c.add("shortcut", "carols")
    c.go()
    assert c.place(first, "shortcut") == c.place(later, "shortcut") == ["carols-copy"]


@pytest.mark.parametrize("used", [False, True])
@pytest.mark.parametrize("kind", ["file", "folder", "shortcut"])
@pytest.mark.parametrize("way", [("own", "carols"), ("carols", "own"), ("carols", "other"), ("carols", None)])
def test_an_item_moved_there_later_is_moved_here(c, way, kind, used):
    own = c.src.add_folder("own")
    before, after = (own if x == "own" else x for x in way)
    sid = c.add(kind, before)
    c.go(False)
    if used:
        _signs_in(c.auth)
    here = {own: c.copy(own, "folder"), "carols": "carols-copy", "other": "other-copy", None: c.tgt.root_id}
    assert c.place(sid, kind) == [here[before]]
    for to in (after, before, after):      # there, back and there again
        c.src.move(sid, to or c.src.root_id)
        c.go()
        assert c.place(sid, kind) == [here[to]]


@pytest.mark.parametrize("used", [False, True])
def test_a_folder_moved_there_takes_in_the_one_it_was_in(c, used):
    """The catch-up tried to put the outer folder into its own inner one, which was still in it."""
    outer = c.src.add_folder("outer")
    inner = c.src.add_folder("inner", parent=outer)
    c.go(False)
    if used:
        _signs_in(c.auth)
    c.src.move(inner, "carols")
    c.src.move(outer, inner)
    c.go()
    assert c.place(inner, "folder") == ["carols-copy"] and c.place(outer, "folder") == [c.copy(inner, "folder")]


@pytest.mark.parametrize("to", ["carols", "other", None])
def test_a_copy_they_moved_in_the_new_workspace_stays_there(c, to):
    fid = c.add("file", "carols")
    c.go(False)
    _signs_in(c.auth)
    c.tgt.move(c.copy(fid), theirs := c.tgt.add_folder("theirs"))
    c.src.move(fid, to or c.src.root_id)
    c.src.touch(fid, OLD.format(1), b"two")
    c.go()
    c.go()
    assert c.place(fid) == [theirs] and c.tgt.content[c.copy(fid)] == b"two"


def test_what_failed_there_is_tried_again(c, monkeypatch):
    """A record of the failure took it for something the walk had already dealt with."""
    fid = c.add("file", "carols")
    with monkeypatch.context() as m:
        m.setattr(drive_engine.DriveMigrator, "_strategies_for", lambda *a: [("server_side", lambda *a: 1 / 0)])
        with pytest.raises(AssertionError, match="'failed': 1"):
            c.go(False)
    c.go()
    assert c.place(fid) == ["carols-copy"]


@pytest.mark.parametrize("ordered", [False, True])
def test_a_copy_lost_in_the_new_workspace_goes_back_where_it_was(c, ordered):
    """The record that the first copy had been put there stood for the second one too."""
    fid = c.add("file", "carols")
    c.go(False)
    first = c.copy(fid)
    c.tgt.trash(first)
    if ordered:      # the repair a person orders
        import finding_repairs
        c.settings.source_read_only = True
        assert finding_repairs.recopy_missing_drive(c.auth, c.db, c.settings, SRC_USER, {"missing": [{"source": fid, "target": first}]},
                                                    apply=True)["errors"] == []
    else:
        c.db.forget_mapping(SRC_USER, fid, "file")
        c.go()
    assert c.copy(fid) != first and c.place(fid) == ["carols-copy"]


@pytest.mark.parametrize("delta", [False, True])
def test_the_rest_of_a_folder_there_comes_after_a_stop(c, delta):
    """A folder brought once was never opened again: what had not been brought by then came loose at the top of the Drive, or
    not at all."""
    part = c.add("folder", "carols")
    c.go(False)
    deep = c.src.add_folder("deeper", parent=part)
    fid = c.src.add_binary("rest.pdf", parent=deep)
    c.go(delta)
    assert c.place(fid) == [c.copy(deep, "folder")] and c.place(deep, "folder") == [c.copy(part, "folder")]


def test_nothing_is_put_into_a_folder_its_owner_binned(c):
    """Google deletes what is in the bin after 30 days."""
    c.go(False)
    _signs_in(c.auth)
    c.tgt.trash("carols-copy")
    fid = c.add("file", "carols")
    c.go()
    assert c.place(fid) == [c.tgt.root_id]
    c.tgt.store["carols-copy"]["trashed"] = False      # taken out of the bin again
    c.go()
    assert c.place(fid) == ["carols-copy"]


def test_a_folder_that_is_not_migrated_leaves_it_at_the_top_until_it_is(c):
    """Noted once: a record written in every catch-up would make each check too old to count."""
    _folder(c.src, "dans", "dan@tenanta.com")
    fid = c.add("file", "dans")
    c.go(False)
    repair.place_unreached(c.auth, c.db, c.settings, apply=True, final=True)
    assert c.place(fid) == [c.tgt.root_id] and c.waits(fid) == "SKIPPED_PARENT_NOT_MIGRATED"
    c.db.conn.execute("UPDATE audit_log SET timestamp='2020-01-01T00:00:00Z' WHERE item_type='placement'")
    c.go()
    assert c.db.get_audit(SRC_USER, fid, "placement")["timestamp"] == "2020-01-01T00:00:00Z"
    _folder(c.tgt, "dans-copy", "dan@tenantb.com")
    c.db.record_mapping("dan@tenanta.com", "dans", "dans-copy", "folder")      # their own run came later
    c.go()
    assert c.place(fid) == ["dans-copy"] and c.waits(fid) == "SUCCESS"


def _may_not_write(monkeypatch, folder):
    update = _DriveFiles._update

    def refused(self, fileId, body=None, media_body=None, addParents="", removeParents="", **kw):
        if addParents == folder:
            raise http_error(403, "insufficientFilePermissions", "The user does not have sufficient permissions for this file.")
        return update(self, fileId, body, media_body, addParents, removeParents, **kw)
    monkeypatch.setattr(_DriveFiles, "_update", refused)


@pytest.mark.parametrize("kind", ["file", "folder", "shortcut"])
def test_a_folder_they_may_not_write_in_shows_it_by_one_shortcut(c, kind, monkeypatch):
    sid = c.add(kind, "carols")
    _may_not_write(monkeypatch, "carols-copy")
    for delta in (False, True, True):
        c.go(delta)
    assert c.place(sid, kind) == [c.tgt.root_id] and c.waits(sid) == "SKIPPED_PARENT_READ_ONLY"
    there = [f["shortcutDetails"]["targetId"] for f in c.tgt.store.values() if f["parents"] == ["carols-copy"]]
    plan = c.src.store[sid].get("shortcutDetails", {}).get("targetId")      # Google makes no shortcut to a shortcut: its like
    assert there == [c.copy(plan) if plan else c.copy(sid, kind)]


def test_too_many_requests_is_not_a_refusal(c, monkeypatch):
    """Google answers 403 to both: the item was left at the top for good, with a shortcut in its place."""
    fid, update, times = c.add("file", "carols"), _DriveFiles._update, iter(range(2))

    def busy(self, fileId, body=None, media_body=None, addParents="", removeParents="", **kw):
        if addParents == "carols-copy" and next(times, None) is not None:
            raise http_error(403, "userRateLimitExceeded", "User Rate Limit Exceeded")
        return update(self, fileId, body, media_body, addParents, removeParents, **kw)
    monkeypatch.setattr(_DriveFiles, "_update", busy)
    monkeypatch.setattr("resilience._wait", lambda s: None)
    c.go(False)
    assert c.place(fid) == ["carols-copy"]


def test_the_copy_keeps_its_time_when_it_is_put_there(c):
    """Google dates a moved file at the move."""
    fid = c.add("file", "carols")
    c.go(False)
    calls = [x for x in c.tgt.calls_to("files.update") if x["fileId"] == c.copy(fid)]
    assert calls[-1]["body"] == {"modifiedTime": c.src.store[fid]["modifiedTime"]} and calls[-2]["addParents"] == "carols-copy"


def test_what_the_colleague_stopped_sharing_there_stays_ended(c):
    """Outside its folder a copy has that folder's people as its own shares; once inside, the folder says who gets in."""
    c.src.add_permission("carols", "user", "reader", email=CLIENT)
    c.tgt.add_permission("carols-copy", "user", "reader", email=CLIENT)
    fid = c.add("file", "carols")
    c.go(False)
    _signs_in(c.auth)
    for p in ("carols-copy", c.copy(fid)):
        c.tgt.remove_permission(p, CLIENT)
    c.go()
    c.go()
    assert c.shares(c.copy(fid)) == {CAROL_NEW: "writer"}      # whose folder it is


def test_the_repair_after_a_run_puts_them_back_though_nothing_failed(c, monkeypatch):
    monkeypatch.setattr(main, "_after_drive", lambda *a, **k: None)
    fid = c.add("file", "carols")
    c.go(False)
    assert c.place(fid) == [c.tgt.root_id]
    repair.run_all(c.db, c.auth, c.settings, apply=True)
    assert c.place(fid) == ["carols-copy"]


@pytest.mark.parametrize("where", ["dans", None])
def test_the_check_knows_what_lies_at_the_top_for_a_reason(c, where):
    """A file in the folder of somebody who is not migrated, or in none at all, read "mapped parent folder IDs differ" for good,
    and with another folder of theirs above that one "folder path differs" too."""
    for name in ("all of dans", "dans"):
        _folder(c.src, name, "dan@tenanta.com")
    c.src.store["dans"]["parents"] = ["all of dans"]
    c.src.store["all of dans"]["parents"] = [c.src.root_id]
    part = c.src.add_folder("part", parent=where or c.src.root_id)
    c.src.store[part]["parents"] = [where] if where else []
    c.src.add_binary("mine.pdf", parent=part)
    c.go(False)

    def check():
        from verify_sample import Verifier
        v = Verifier(c.auth, c.db, c.settings, SRC_USER, TGT_USER)
        res = v.drive()
        verification_coverage.drive(v, res)
        return [x["diffs"] for x in res["differences"]]
    assert check() == []
    c.tgt.move(c.copy(part, "folder"), c.tgt.add_folder("elsewhere"))
    assert ["lies in another folder there"] in check()


# ------------------------------------------------- their star and their colour on what a colleague owns (lesson 269)

def _check(c):
    return verify_sample.run(c.auth, c.db, c.settings, [SRC_USER], ("drive",), progress=lambda *_: None)["users"][SRC_USER]["drive"]


RED, GREEN, GREY = "#ac725e", "#16a765", "#8f8f8f"


def test_a_star_and_a_colour_on_a_colleagues_folder_arrive_once(c):
    """The folder comes with its owner, and both are the person's own: every one was lost, and nothing said so."""
    has = lambda name: [c.tgt.store[f"{name}-copy"].get(k) for k in ("starred", "folderColorRgb")]      # noqa: E731
    c.src.store["carols"].update(starred=True, folderColorRgb=RED)
    c.src.store["other"]["folderColorRgb"] = GREY      # what Google says of a folder nobody gave a colour
    c.go(False)
    assert has("carols") == [True, RED] and has("other") == [None, None]
    _signs_in(c.auth)
    c.tgt.store["carols-copy"].update(starred=False, folderColorRgb=GREY)      # theirs to take off
    c.tgt.store["other-copy"]["folderColorRgb"] = GREEN      # and to choose
    c.src.store["other"].update(starred=True, folderColorRgb=RED)
    c.go()
    assert has("carols") == [False, GREY] and has("other") == [True, GREEN] and _check(c)["differences"] == []
    c.tgt.reset_calls()
    c.go()
    assert not [x for m in ("files.get", "files.update") for x in c.tgt.calls_to(m) if x["fileId"] in ("carols-copy", "other-copy")]


def test_a_star_waits_until_the_item_is_open_to_them(c):
    c.src.store["carols"]["starred"] = True
    later = c.tgt.store.pop("carols-copy")
    c.go(False)
    assert _check(c)["differences"] == []      # the missing access is its owner's finding
    c.tgt.store["carols-copy"] = later
    c.go()
    assert later["starred"]


def test_a_star_google_refuses_is_on_record_and_not_asked_for_again(c, monkeypatch):
    update, asked = _DriveFiles._update, []

    def refused(self, fileId, body=None, **kw):
        if "starred" in (body or {}):
            asked.append(fileId)
            raise http_error(403, "insufficientFilePermissions", "The user does not have sufficient permissions for this file.")
        return update(self, fileId, body, **kw)
    monkeypatch.setattr(_DriveFiles, "_update", refused)
    c.src.store["carols"]["starred"] = True
    for delta in (False, True):
        c.go(delta)
    row = c.db.get_audit(SRC_USER, "carols", "carried")
    assert asked == ["carols-copy"] and row["status"] == "CARRIED_DROPPED" and row["error_message"].startswith("starred: ")


def test_a_star_leaves_the_items_time_alone(c, monkeypatch):
    """Google does not say whether one moves it. If so, its owner puts the time back: who starred it may only read it."""
    update, theirs = _DriveFiles._update, c.auth.target_drive(CAROL_NEW)
    theirs.store["carols-copy"] = c.tgt.store["carols-copy"]      # one folder, two people

    def moves(self, fileId, body=None, **kw):
        out = update(self, fileId, body, **kw)
        if "starred" in (body or {}):
            out["modifiedTime"] = self.s.store[fileId]["modifiedTime"] = "2030-01-01T00:00:00Z"
        return out
    monkeypatch.setattr(_DriveFiles, "_update", moves)
    c.src.store["carols"]["starred"] = True
    c.go(False)
    assert c.tgt.store["carols-copy"]["starred"] and c.tgt.store["carols-copy"]["modifiedTime"] == "2024-01-01T00:00:00Z"
    assert [x["body"] for x in theirs.calls_to("files.update")] == [{"modifiedTime": "2024-01-01T00:00:00Z"}]


def test_the_check_names_what_never_came_and_the_repair_puts_it_on(c, monkeypatch):
    monkeypatch.setattr(main, "_after_drive", lambda *a, **k: None)      # a migration from before it
    c.src.store["carols"].update(starred=True, folderColorRgb=RED)
    c.go(False)
    found = _check(c)
    assert [(x["item"], x["diffs"]) for x in found["differences"]] == [
        ("carols", ["setting not carried: the star", "setting not carried: the folder colour"])]
    c.settings.source_read_only = True
    done = finding_repairs.repair_drive(c.auth, c.db, c.settings, SRC_USER, found, apply=True)
    assert (done["changed"], done["errors"]) == (1, []) and c.tgt.store["carols-copy"]["starred"]
    assert c.tgt.store["carols-copy"]["folderColorRgb"] == RED
    assert _check(c)["differences"] == []
