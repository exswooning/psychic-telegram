"""A catch-up brings what the old side changed since and leaves what people did in the new Workspace (lessons 229 to 232).
test_drive_histories plays both sides at random; these name what it, and infinexcreation.com's own files, found."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import account_in_use
import api_server
import drive_engine
import finding_repairs as F
import form_relink
import migration_comments
import native_api
import repair
from db import bulk_seed_identities
from resilience import DailyQuotaGuard, PermanentAPIError
from tests.conftest import SRC_USER, TGT_USER
from tests.fakes import _DrivePermissions, http_error
from tests.test_account_in_use import _signs_in
from verify_sample import compare_grants

BOB, BOB_NEW, CLIENT = "bob@tenanta.com", "bob@tenantb.com", "client@x.com"
OLD, THEIRS = "2098-01-0{}T00:00:00Z", "2099-01-02T00:00:00Z"      # a later change there, and one here
SOON = (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
FORM = "application/vnd.google-apps.form"


@pytest.fixture
def d(auth, db, settings, identity, monkeypatch):
    bulk_seed_identities(db, [(BOB, BOB_NEW)])
    settings.rewrite_drive_links = False
    monkeypatch.setattr(drive_engine, "MTIME_RECHECK_ROUNDS", 1)
    monkeypatch.setattr(drive_engine, "STAGING_SETTLE_SEC", 0)

    def go(delta=True):
        st = settings
        if delta and account_in_use.in_use(auth, db, SRC_USER, TGT_USER):      # as main does before each
            st = account_in_use.careful(settings)
        quota = DailyQuotaGuard(db, TGT_USER, st.effective_upload_cap())
        out = drive_engine.DriveMigrator(auth, db, st, SRC_USER, TGT_USER, quota).run(delta=delta)
        assert not out.get("failed"), out
    src, tgt = auth.source_drive(SRC_USER, writable=True), auth.target_drive(TGT_USER)
    return SimpleNamespace(
        src=src, tgt=tgt, go=go, auth=auth, db=db, settings=settings,
        copy=lambda sid, kind="file": db.get_target_id(SRC_USER, sid, kind),
        shares=lambda tid: {p.get("emailAddress") or p["type"]: p["role"] for p in tgt.perms[tid] if p["role"] != "owner"},
        by_hand=lambda: [r["reason"] for r in api_server._uncopyable(db.conn)[1]])


def _says(svc, fid):
    return [(c["content"].split("] ")[-1], [r["content"].split("] ")[-1] for r in c["replies"]]) for c in svc.comment_store[fid]]


# ------------------------------------------------------------------ what they did in the new Workspace stays (lesson 229)

@pytest.mark.parametrize("used", [False, True])
def test_a_share_made_in_the_new_account_stays(d, used):
    """A colleague's access the old file did not have was taken for one ended there: gone within half an hour."""
    fid = d.src.add_binary("plan.pdf", data=b"x")
    d.src.add_permission(fid, "user", "reader", email=CLIENT)
    d.go(False)
    if used:
        _signs_in(d.auth)
    d.tgt.add_permission(d.copy(fid), "user", "writer", email=BOB_NEW)
    d.go()
    assert d.shares(d.copy(fid)) == {CLIENT: "reader", BOB_NEW: "writer"}


@pytest.mark.parametrize("used", [False, True])
def test_a_folders_time_follows_when_nothing_else_of_it_changed(d, used):
    """Shared there with somebody who has no account here, only its time moved. Where its owner had signed in to the new
    account nobody put that on the copy: the folder read "modified time not preserved" from then on (lesson 323)."""
    box = d.src.add_folder("Plans", mtime="2024-01-01T00:00:00Z")
    d.go(False)
    if used:
        _signs_in(d.auth)
    d.src.add_permission(box, "user", "reader", email="gone@tenanta.com")
    d.src.store[box]["modifiedTime"] = OLD.format(1)
    d.go()
    mine = d.tgt.store[d.copy(box, "folder")]
    assert mine["modifiedTime"][:19] == OLD.format(1)[:19]
    mine.update(name="Mine", modifiedTime=THEIRS)      # and what they do with it after that is theirs
    d.go()
    assert (mine["name"], mine["modifiedTime"][:19]) == ("Mine", (THEIRS if used else OLD.format(1))[:19])


def test_a_share_ended_there_and_given_again_here_stays(d):
    """Google writes some addresses with capitals: the end was noted under another name than the share, which so still
    counted as Bitport's own."""
    fid, who = d.src.add_binary("plan.pdf", data=b"x"), "Client@X.com"
    d.src.add_permission(fid, "user", "reader", email=who)
    d.go(False)
    d.src.remove_permission(fid, who)
    d.go()
    assert d.shares(d.copy(fid)) == {}
    d.tgt.add_permission(d.copy(fid), "user", "reader", email=who)
    d.go()
    assert d.shares(d.copy(fid)) == {who: "reader"}


def test_a_share_ended_on_both_sides_and_made_again_arrives(d):
    """The record of the first one kept the second out: nobody shared the file any more, so it was not looked at."""
    fid = d.src.add_binary("plan.pdf", data=b"x")
    d.src.add_permission(fid, "user", "reader", email=CLIENT)
    d.go(False)
    _signs_in(d.auth)
    d.src.remove_permission(fid, CLIENT)
    d.tgt.remove_permission(d.copy(fid), CLIENT)
    d.go()
    d.src.add_permission(fid, "user", "writer", email=CLIENT)
    d.go()
    assert d.shares(d.copy(fid)) == {CLIENT: "writer"}


@pytest.mark.parametrize("used", [False, True])
def test_a_better_role_on_a_file_of_a_shared_folder_comes_and_goes(d, used):
    """Each file was given the folder's shares as its own, which Google does not keep: Bitport's record of them made a better
    role look ended by the person, so it never came. And one that had ended stayed, for the folder still let them read."""
    folder = d.src.add_folder("Plans")
    fid = d.src.add_binary("plan.pdf", data=b"x", parent=folder)
    d.src.add_permission(folder, "user", "reader", email=BOB)
    d.go(False)
    assert not [c for c in d.tgt.calls_to("permissions.create") if c["fileId"] == d.copy(fid)]
    if used:
        _signs_in(d.auth)
    d.src.add_permission(fid, "user", "writer", email=BOB)
    d.go()
    assert d.shares(d.copy(fid)) == {BOB_NEW: "writer"}
    d.src.remove_permission(fid, BOB)
    d.go()
    assert d.shares(d.copy(fid)) == {} and [p["role"] for p in d.tgt.access(d.copy(fid)) if p.get("emailAddress") == BOB_NEW] == ["reader"]


def test_a_new_shortcut_never_lands_in_a_folder_they_binned(d):
    """Google deletes what is in the bin after 30 days."""
    folder, fid = d.src.add_folder("Plans"), d.src.add_binary("plan.pdf", data=b"x")
    d.go(False)
    _signs_in(d.auth)
    d.tgt.trash(d.copy(folder, "folder"))
    d.src.add_shortcut("to the plan", fid, parent=folder)
    d.go()
    assert [s["parents"] for s in d.tgt.by_name("to the plan")] == [[d.tgt.root_id]]


def test_a_share_folded_into_the_folders_is_given_again_once_that_ends(d):
    """Google drops a file's own share where its folder gives as much. It read as one the person had taken away."""
    folder = d.src.add_folder("Plans")
    fid = d.src.add_binary("plan.pdf", data=b"x", parent=folder)
    d.src.add_permission(fid, "user", "reader", email=CLIENT)
    d.go(False)
    _signs_in(d.auth)
    d.src.add_permission(folder, "user", "writer", email=CLIENT)
    d.go()
    d.tgt.perms[d.copy(fid)].clear()
    d.go()
    d.src.remove_permission(folder, CLIENT)
    d.go()
    assert d.shares(d.copy(folder, "folder")) == {} and d.shares(d.copy(fid)) == {CLIENT: "reader"}


def test_a_share_that_outlived_the_old_one_is_theirs_alone(d):
    """They had given it another role, so it stayed when the old one ended; made anew there after they had ended theirs too,
    the first one's record said it had been given and taken away."""
    fid = d.src.add_binary("plan.pdf", data=b"x")
    d.src.add_permission(fid, "user", "reader", email=CLIENT)
    d.go(False)
    _signs_in(d.auth)
    next(p for p in d.tgt.perms[d.copy(fid)] if p.get("emailAddress") == CLIENT)["role"] = "writer"
    d.src.remove_permission(fid, CLIENT)
    d.go()
    assert d.shares(d.copy(fid)) == {CLIENT: "writer"}
    d.tgt.remove_permission(d.copy(fid), CLIENT)
    d.src.add_permission(fid, "user", "commenter", email=CLIENT)
    d.go()
    assert d.shares(d.copy(fid)) == {CLIENT: "commenter"}


def test_a_share_both_sides_made_and_this_one_ended_stays_ended(d):
    """No record of Bitport's named it, so it was given once more."""
    fid = d.src.add_binary("plan.pdf", data=b"x")
    d.go(False)
    _signs_in(d.auth)
    d.src.add_permission(fid, "user", "reader", email=CLIENT)
    d.tgt.add_permission(d.copy(fid), "user", "reader", email=CLIENT)
    d.go()
    d.tgt.remove_permission(d.copy(fid), CLIENT)
    d.go()
    assert d.shares(d.copy(fid)) == {}


@pytest.mark.parametrize("then", ["rename", "share", "move", "nothing"])
@pytest.mark.parametrize("who", ["the owner", "a colleague"])
def test_an_edit_is_never_written_over(d, who, then):
    """Only the copy's time told of an edit, and whatever Bitport carried next put that time back. A colleague's edit in a
    copy whose owner has not signed in yet was not looked for at all."""
    fid, folder = d.src.add_native("Plan"), d.src.add_folder("Plans")
    d.go(False)
    copy = d.copy(fid)
    if who == "the owner":
        _signs_in(d.auth)
    d.tgt.edit_native(copy, b"theirs", THEIRS, by=None if who == "the owner" else BOB_NEW)
    if then == "rename":
        d.src.rename(fid, "Plan 2")
    elif then == "share":
        d.src.add_permission(fid, "user", "reader", email=CLIENT)
    elif then == "move":
        d.src.move(fid, folder)
    d.src.touch(fid, OLD.format(1))
    d.go()
    assert d.tgt.store[copy]["modifiedTime"] == THEIRS and not d.by_hand()
    d.src.edit_native(fid, b"old side", OLD.format(2))
    d.go()
    assert d.tgt.exports[copy] == b"theirs" and d.tgt.store[copy]["modifiedTime"] == THEIRS
    assert len(d.by_hand()) == 1 and "the new one's version was kept" in d.by_hand()[0]


def test_a_write_of_bitports_own_that_no_record_names_is_not_an_edit(d):
    """A Doc repaired by hand on 30 Dec 2026: Bitport writes in the owner's name, and they had not signed in yet."""
    fid = d.src.add_native("Quotation Format")
    d.go(False)
    with d.db.write() as conn:
        conn.execute("UPDATE audit_log SET timestamp='2026-12-30T08:49:06Z' WHERE item_type='file'")
    d.tgt._revisions[d.copy(fid)].append({"id": "r9", "modifiedTime": "2026-12-30T09:01:10Z", "lastModifyingUser": {"me": True}})
    d.go()
    _signs_in(d.auth)
    d.src.edit_native(fid, b"old side", OLD.format(1))
    d.go()
    assert d.tgt.exports[d.copy(fid)] == b"old side" and not d.by_hand()


def test_a_copy_they_deleted_is_left_alone(d):
    """Each change on the old side failed on it, in every catch-up."""
    fid = d.src.add_binary("plan.pdf", data=b"x")
    d.go(False)
    _signs_in(d.auth)
    d.tgt.files().delete(fileId=d.copy(fid)).execute()
    d.src.rename(fid, "plan 2.pdf")
    d.src.touch(fid, OLD.format(1), b"y")
    d.go()                      # the fixture fails on a failed item


@pytest.mark.parametrize("asked", [False, True])
def test_a_repair_nobody_asked_for_leaves_an_edit(d, asked, monkeypatch):
    fid = d.src.add_native("Plan", kind="spreadsheet", mtime="2026-12-01T00:00:00Z")
    d.src.add_permission(fid, "user", "reader", email=CLIENT)
    d.go(False)
    copy = d.copy(fid)
    d.tgt.remove_permission(copy, CLIENT)
    d.tgt.edit_native(copy, b"theirs", THEIRS, by=BOB_NEW)
    d.src.edit_native(fid, b"old side", OLD.format(1))
    d.go()
    assert len(d.by_hand()) == 1

    def rewrite(*a):
        d.tgt.edit_native(copy, b"old side", OLD.format(1))
        return {"changed": 1, "verified": 1}
    monkeypatch.setattr(F, "_content_repair", rewrite)
    d.settings.source_read_only, d.settings.unasked = True, not asked
    out = F.repair_drive(d.auth, d.db, d.settings, SRC_USER, {"differences": [{"source": fid, "target": copy, "diffs": [
        "content differs", f"grant missing on the target: ['user', '{CLIENT}', 'reader']"]}]}, apply=True)
    assert not out["errors"] and d.shares(copy) == {CLIENT: "reader"}      # what never arrived comes all the same
    assert d.tgt.exports[copy] == (b"old side" if asked else b"theirs")
    assert d.tgt.store[copy]["modifiedTime"] == (OLD.format(1) if asked else THEIRS)
    assert [len(out["needsPerson"]), len(d.by_hand())] == ([0, 0] if asked else [1, 1])


def test_the_time_repair_leaves_a_colleagues_edit(d):
    mine, theirs = d.src.add_native("Mine"), d.src.add_native("Theirs")
    d.go(False)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    d.tgt.touch(d.copy(mine), now)                                       # moved by Google, minutes after a write
    d.tgt.edit_native(d.copy(theirs), b"theirs", THEIRS, by=BOB_NEW)
    assert repair.fix_modified_times(d.auth, d.db, d.settings, apply=True, users={SRC_USER})["fixed"] == 1
    assert d.tgt.store[d.copy(mine)]["modifiedTime"] == d.src.store[mine]["modifiedTime"]
    assert d.tgt.store[d.copy(theirs)]["modifiedTime"] == THEIRS


def test_the_tab_a_link_made_by_hand_adds_is_nobodys_edit(d, monkeypatch):
    sheet, form = d.src.add_native("Answers", kind="spreadsheet"), d.src.add_native("Signup", kind="form")
    d.go(False)
    copy = d.copy(sheet)
    d.db.log_audit(SRC_USER, form, "form_link", "RELINK_BY_HAND", f"sheet: {sheet}")
    monkeypatch.setattr(d.auth, "api", lambda *a: SimpleNamespace(forms=lambda: SimpleNamespace(
        get=lambda **kw: SimpleNamespace(execute=lambda: {"linkedSheetId": copy}))), raising=False)
    with d.db.write() as conn:
        conn.execute("UPDATE audit_log SET timestamp='2026-12-30T08:00:00Z' WHERE item_type='file'")
        conn.execute("DELETE FROM event_stamps")
    d.tgt.edit_native(copy, b"one tab more", "2026-12-30T10:00:00Z", by="admin@tenantb.com")
    call = lambda fn, **kw: fn()      # noqa: E731
    edited = lambda: account_in_use.copy_edited(d.db, d.tgt, call, SRC_USER, sheet, copy)      # noqa: E731
    assert edited()
    assert form_relink.linked_forms(d.auth, d.db, sheet, copy) == 1 and not edited()


# ------------------------------------------------------------------ what the old side changed since arrives (lesson 230)

def test_sharing_follows_the_old_side(d):
    """An outsider's access and a link stayed open after the old side had closed them; a folder's was never looked at."""
    items = [(d.src.add_binary("plan.pdf", data=b"x"), "file"), (d.src.add_folder("Plans"), "folder")]
    for fid, _ in items:
        d.src.add_permission(fid, "user", "reader", email=CLIENT)
        d.src.add_permission(fid, "user", "writer", email=BOB)
        d.src.add_permission(fid, "anyone", "reader")
    d.go(False)
    assert [d.shares(d.copy(*i)) for i in items] == [{CLIENT: "reader", BOB_NEW: "writer", "anyone": "reader"}] * 2
    for fid, _ in items:
        d.src.perms[fid] = [{**p, "role": "commenter"} for p in d.src.perms[fid] if p.get("emailAddress") == CLIENT]
        d.src.touch(fid, OLD.format(1))
    d.go()
    assert [d.shares(d.copy(*i)) for i in items] == [{CLIENT: "commenter"}] * 2


def test_an_end_date_of_a_share_is_carried_followed_and_checked(d):
    """expirationTime was read from an answer that had not been asked for it: a share with an end date had none after."""
    fid = d.src.add_binary("plan.pdf", data=b"x")
    d.src.add_permission(fid, "user", "reader", email=CLIENT)["expirationTime"] = SOON
    d.go(False)
    ours = d.tgt.perms[d.copy(fid)]
    assert [p.get("expirationTime") for p in ours] == [SOON]
    grants = lambda: compare_grants(d.src.perms[fid], ours, lambda e: e, "tenanta.com", "tenantb.com", set(), fid)      # noqa: E731
    assert not grants()["missing"]
    d.src.perms[fid][0].pop("expirationTime")
    assert grants()["missing"] == [["user", CLIENT, "reader"]]
    d.src.touch(fid, OLD.format(1))
    d.go()
    assert not grants()["missing"] and "expirationTime" not in ours[0]
    d.src.perms[fid][0]["expirationTime"] = SOON
    F._repair_grants(d.auth, d.db, d.settings, SRC_USER, TGT_USER, fid, d.copy(fid))
    assert not grants()["missing"] and not grants()["extra"]


@pytest.mark.parametrize("batched", [False, True])
def test_a_share_arrives_where_google_takes_no_end_date(d, batched, monkeypatch):
    """The refusal would have cost the whole share, and in a catch-up every other one of the file."""
    class Batch:
        def __init__(self, **kw):
            self.rows = []

        def add(self, request, request_id, callback):
            self.rows.append((request, request_id, callback))

        def execute(self):
            for request, rid, done in self.rows:
                try:
                    done(rid, request.execute(), None)
                except Exception as exc:      # noqa: BLE001
                    done(rid, None, exc)
    if batched:
        d.tgt._http, d.settings.acl_batch_size = object(), 20
        monkeypatch.setattr("googleapiclient.http.BatchHttpRequest", Batch)
    for method in ("_create", "_update"):
        def refuse(self, body, real=getattr(_DrivePermissions, method), **kw):
            if body.get("expirationTime"):
                raise http_error(403, "cannotSetExpiration", "Expiration dates cannot be set on this item.")
            return real(self, body=body, **kw)
        monkeypatch.setattr(_DrivePermissions, method, refuse)
    fid = d.src.add_binary("plan.pdf", data=b"x")
    d.src.add_permission(fid, "user", "reader", email=CLIENT)["expirationTime"] = SOON
    d.src.add_permission(fid, "user", "reader", email="other@x.com")
    d.go(False)
    assert d.shares(d.copy(fid)) == {CLIENT: "reader", "other@x.com": "reader"}
    d.src.add_permission(fid, "user", "writer", email=BOB)
    d.src.touch(fid, OLD.format(1))
    d.go()
    assert d.shares(d.copy(fid)) == {CLIENT: "reader", "other@x.com": "reader", BOB_NEW: "writer"}
    seen = d.tgt.store[d.copy(fid)]["version"]
    d.go()
    assert d.tgt.store[d.copy(fid)]["version"] == seen                         # and nothing is written over and over
    left = F._repair_grants(d.auth, d.db, d.settings, SRC_USER, TGT_USER, fid, d.copy(fid))      # and it goes on being named
    assert left[0] == 0 and "takes no end date" in left[1] and "by hand" in left[1]


def test_what_a_person_sees_of_an_item_follows(d):
    """Star, description, colour, settings and lock stayed as they were on the day of the first copy."""
    folder, doc = d.src.add_folder("Plans"), d.src.add_native("Plan")
    link = d.src.add_shortcut("Plan here", doc)
    d.go(False)
    d.src.store[folder].update(starred=True, description="all plans", folderColorRgb="#ac725e")
    d.src.store[doc].update(starred=True, description="the plan", copyRequiresWriterPermission=True,
                            contentRestrictions=[{"readOnly": True, "reason": "final"}])
    d.src.store[link].update(starred=True, name="Plan there", parents=[folder])
    for fid in (folder, doc, link):
        d.src.touch(fid, OLD.format(1))
    d.go()
    shown = lambda svc, fid: {k: svc.store[fid].get(k) for k in (      # noqa: E731
        "name", "starred", "description", "folderColorRgb", "copyRequiresWriterPermission", "contentRestrictions", "modifiedTime")}
    for fid, kind in ((folder, "folder"), (doc, "file"), (link, "shortcut")):
        assert shown(d.tgt, d.copy(fid, kind)) == shown(d.src, fid), kind
    assert d.tgt.store[d.copy(link, "shortcut")]["parents"] == [d.copy(folder, "folder")]


def test_new_and_edited_comments_arrive(d):
    fid = d.src.add_native("Plan")
    d.src.add_comment(fid, "first")
    d.go(False)
    d.src.comment_store[fid][0]["content"] = "first, put better"
    d.src.comment_store[fid][0]["replies"].append({"id": "r1", "content": "agreed", "author": {"displayName": "Bob"}})
    d.src.comment_on(fid, "second", OLD.format(1))
    d.go()
    assert _says(d.tgt, d.copy(fid)) == [("first, put better", ["agreed"]), ("second", [])]
    assert d.tgt.store[d.copy(fid)]["modifiedTime"] == OLD.format(1)


def test_a_new_comment_waits_for_a_person_where_somebody_outside_can_open_the_copy(d):
    """Google decides whom it emails about a comment, and nobody outside is to hear of a migration."""
    fid = d.src.add_native("Plan")
    d.src.add_comment(fid, "first")
    d.src.add_permission(fid, "user", "reader", email=CLIENT)
    d.go(False)
    d.src.comment_on(fid, "second", OLD.format(1))
    d.go()
    assert _says(d.tgt, d.copy(fid)) == [("first", [])]
    assert len(d.by_hand()) == 1 and d.by_hand()[0].startswith("1 new comment not migrated")
    d.settings.source_read_only = True
    F.repair_drive(d.auth, d.db, d.settings, SRC_USER, {"differences": [
        {"source": fid, "target": d.copy(fid), "scope": "drive-comments", "diffs": ["thread missing"]}]}, apply=True)      # asked for
    assert _says(d.tgt, d.copy(fid)) == [("first", []), ("second", [])] and not d.by_hand()


@pytest.mark.parametrize("route", ["server_side", "download_upload", "rebuilt"])
def test_every_way_of_copying_carries_the_description_and_the_star(d, route, monkeypatch):
    """Each way added the description by itself: an imported Doc and a rebuilt Form went without."""
    kind = "form" if route == "rebuilt" else "document"
    fid = d.src.add_native("Signup", kind=kind)
    d.src.store[fid].update(description="for the fair", starred=True)
    if route == "rebuilt":
        d.settings.source_read_only = True
        monkeypatch.setattr(d.auth, "api", lambda *a: None, raising=False)
        monkeypatch.setitem(native_api.REBUILDERS, FORM, lambda s, t, sid, name, run: (d.tgt.add_native(name, kind="form"), "rebuilt"))
    else:
        d.settings.transfer_mode = route
    d.go(False)
    got = d.tgt.store[d.copy(fid)]
    assert (got.get("description"), got.get("starred")) == ("for the fair", True)


def test_a_form_edited_later_is_named(d):
    """Google offers no way to bring that into the copy: it was skipped without a word."""
    fid = d.src.add_native("Signup", kind="form")
    d.go(False)
    d.src.rename(fid, "Sign-up")
    d.src.touch(fid, OLD.format(1))
    d.go()
    assert not d.by_hand()                                               # renamed only
    d.src.edit_native(fid, b"one question more", OLD.format(2))
    d.go()
    assert len(d.by_hand()) == 1 and "Make the same change there by hand" in d.by_hand()[0]


@pytest.mark.parametrize("recorded", [True, False])
def test_a_form_made_new_through_the_api_is_not_called_edited(d, recorded, monkeypatch):
    """Two of rohan@infinexcreation.com's Forms, last changed on 7 and 8 December and migrated on the 26th, were named at
    every catch-up as edited since: this route kept no time with what it migrated (lesson 233)."""
    d.settings.source_read_only, d.settings.transfer_mode = True, "download_upload"
    monkeypatch.setattr(d.auth, "api", lambda *a: None, raising=False)
    monkeypatch.setitem(native_api.REBUILDERS, FORM, lambda s, t, sid, name, run: (d.tgt.add_native(name, kind="form"), "rebuilt"))
    fid = d.src.add_native("Signup", kind="form", mtime="2025-12-08T03:53:02.404Z")
    d.go(False)
    row = d.db.get_audit(SRC_USER, fid, "file")
    assert "native_api" in row["error_message"]
    if recorded:
        assert row["modified_time"] == "2025-12-08T03:53:02.404Z"
    else:                                                                # migrated before the fix, and named once already
        with d.db.write() as conn:
            conn.execute("UPDATE audit_log SET modified_time=NULL WHERE item_id=?", (fid,))
        d.db.log_audit(SRC_USER, fid, "file_edited_twice", "KEPT_NEW_EDIT", "Signup")
    d.go()
    assert not d.by_hand()
    d.src.edit_native(fid, b"one question more", OLD.format(2))          # and a real edit is still named
    d.go()
    assert len(d.by_hand()) == 1


# ------------------------------------------------------------------ and two more on the way

@pytest.mark.parametrize("kind", ["comment", "acl"])
@pytest.mark.parametrize("then, status", [("reads", "SUCCESS"), ("fails", "FAILED"), ("gone", "SOURCE_GONE")])
def test_what_fails_twice_is_not_called_done(d, kind, then, status, monkeypatch):
    """The repair's second try of a file's comments or sharing wrote "read again by repair", whatever came of it (lesson 231)."""
    fid = d.src.add_binary("a.pdf", data=b"x")
    d.go(False)
    key = fid if kind == "comment" else f"{fid}:(list-failed)"
    d.db.log_audit(SRC_USER, key, kind, "FAILED", repair.NOT_FOUND)

    def refuse(*a, **k):
        raise PermanentAPIError(f"HTTP 404: {repair.NOT_FOUND}: {fid}")
    if then != "reads":
        monkeypatch.setattr(*((migration_comments, "list_threads") if kind == "comment" else (drive_engine, "every_permission")), refuse)
    if then == "gone":
        del d.src.store[fid]
    out = repair.retry_unreadable_reads(d.auth, d.db, d.settings, apply=True)
    assert d.db.get_audit(SRC_USER, key, kind)["status"] == status
    assert (out["fixed"], len(out["errors"])) == ((0, 1) if status == "FAILED" else (1, 0))


def test_a_form_google_copies_along_with_a_backup_goes_to_the_trash(d, monkeypatch):
    """rohan@infinexcreation.com's Drive, 31 Dec 2026: "Copy of Requirement Collection Form", open for answers (lesson 232)."""
    sheet, form = d.src.add_native("Answers", kind="spreadsheet"), d.src.add_native("Signup", kind="form")
    d.go(False)
    copy = d.copy(sheet)
    d.tgt.store[d.copy(form)]["linkedSheetId"] = copy
    own = d.tgt.add_native("Copy of Signup", kind="form")                 # somebody's own, of the same name
    monkeypatch.setattr(d.auth, "api", lambda *a: SimpleNamespace(forms=lambda: SimpleNamespace(
        get=lambda formId, **kw: SimpleNamespace(execute=lambda: {"linkedSheetId": d.tgt.store[formId].get("linkedSheetId")}))),
        raising=False)
    left = d.tgt.add_native("Copy of Signup", kind="form")                # beside a backup an earlier release made
    d.tgt.store[left]["linkedSheetId"] = "old-backup"
    F.record(d.db, SRC_USER, "drive-backup", f"{sheet}:old-backup", "RETAINED", {"target": copy, "backup": "old-backup"})
    F._backup(d.auth, TGT_USER, d.db, SRC_USER, sheet, copy, F._meta(d.tgt, copy)[0])
    forms = {f["id"]: bool(f.get("trashed")) for f in d.tgt.store.values() if f["mimeType"] == FORM}
    assert len(forms) == 4 and [forms.pop(i) for i in (own, d.copy(form), left)] == [False, False, True]
    assert list(forms.values()) == [True]                                 # the one that came with this backup
