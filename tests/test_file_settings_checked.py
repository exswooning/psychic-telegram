"""The one-to-one check compared a file's name, type, content, time, folder and sharing, and none of its settings: a copy
without its star, description, colour, lock or download rule read as identical (lesson 263)."""
import pytest

import finding_repairs as F
import known_issues
import verification_coverage
from drive_engine import _LOOKS, CLOSED_THERE, SETTING_TEXT, setting_diffs
from tests.conftest import SRC_USER, TGT_USER
from tests.fakes import LIMITED, http_error
from tests.test_catch_up_both_sides import BOB_NEW, THEIRS, d  # noqa: F401
from verify_sample import DRIVE_META_FIELDS, Verifier, compare_drive_file

LOCK = [{"readOnly": True, "reason": "signed"}]
HAS = {"starred": True, "description": "the signed one", "copyRequiresWriterPermission": True, "writersCanShare": False,
       "contentRestrictions": LOCK}
PLAIN = {"starred": False, "description": None, "copyRequiresWriterPermission": False, "writersCanShare": True,
         "contentRestrictions": [{"readOnly": False}]}


@pytest.fixture
def w(d):  # noqa: F811
    """A file with every setting, a coloured folder that only chosen people may open, and a starred shortcut, migrated."""
    d.settings.source_read_only = True
    d.box, d.fid = d.src.add_folder("Box"), d.src.add_binary("deed.pdf", data=b"x")
    d.link = d.src.add_shortcut("to the deed", d.fid)
    d.src.store[d.box].update({"folderColorRgb": "#f83a22", LIMITED: True})
    d.src.store[d.fid].update(HAS)
    d.src.store[d.link].update(starred=True, description="look here")
    d.go(False)
    d.there, d.box_there, d.link_there = (d.tgt.store[d.copy(i, k)] for i, k in ((d.fid, "file"), (d.box, "folder"), (d.link, "shortcut")))

    def check():
        v = Verifier(d.auth, d.db, d.settings, SRC_USER, TGT_USER)
        res = v.drive()
        verification_coverage.drive(v, res)
        return res
    d.check = check
    d.repair = lambda found: F.repair_drive(d.auth, d.db, d.settings, SRC_USER, found, apply=True)
    return d


def test_every_setting_a_copy_lost_is_named_and_put_back(w):
    assert w.check()["differences"] == []
    w.there.update(PLAIN)
    w.box_there.update({"folderColorRgb": None, LIMITED: False})
    w.link_there.update(starred=False, description=None)
    found = w.check()
    assert {x["item"]: x["diffs"] for x in found["differences"]} == {name: [f"setting not carried: {SETTING_TEXT[k]}" for k in lost] for name, lost in {
        "Box": ["folderColorRgb", LIMITED], "to the deed": ["starred", "description"],
        "deed.pdf": [*(k for k in _LOOKS if k in HAS), "lock"]}.items()}
    assert {known_issues.classify("drive", x) for x in found["differences"]} == {"drive.settings"}
    out = w.repair(found)
    assert (out["candidates"], out["changed"], out["errors"]) == (3, 3, [])
    assert {k: w.there[k] for k in HAS} == HAS and w.box_there["folderColorRgb"] == "#f83a22" and w.box_there[LIMITED]
    assert w.link_there["starred"] and w.link_there["description"] == "look here"
    assert w.check()["differences"] == []      # their times too


def test_what_only_the_copy_has_is_theirs(w):
    """But a folder closed there alone took the access of everybody its folder lets in: named, and opened by a repair."""
    w.src.store[w.fid].update(PLAIN)
    w.src.store[w.box].update({"folderColorRgb": None, LIMITED: False})
    w.src.store[w.link].update(starred=False, description=None)
    found = w.check()
    assert [(x["item"], x["diffs"]) for x in found["differences"]] == [("Box", [f"setting not carried: {CLOSED_THERE}"])]
    assert w.repair(found)["errors"] == [] and not w.box_there[LIMITED] and w.box_there["folderColorRgb"]
    assert w.check()["differences"] == []


def test_a_setting_goes_back_on_a_copy_somebody_works_in_and_their_edit_stays(w):
    """Its owner has not signed in yet, a colleague has: what differs in the content is the colleague's work."""
    w.there.update(starred=False, contentRestrictions=[])
    w.tgt.content[w.copy(w.fid)] = b"theirs"
    w.there["modifiedTime"] = THEIRS
    w.tgt._new_revision(w.copy(w.fid), BOB_NEW)
    w.settings.unasked = True
    out = w.repair({"differences": [{"source": w.fid, "target": w.copy(w.fid), "diffs": [
        "content differs when exported", "setting not carried: the star"]}]})
    assert len(out["needsPerson"]) == 1 and out["errors"] == []
    assert w.there["starred"] and w.there["contentRestrictions"] == LOCK
    assert w.tgt.content[w.copy(w.fid)] == b"theirs" and w.there["modifiedTime"] == THEIRS


def test_an_edit_in_the_old_workspace_explains_it_until_the_next_catch_up(w):
    w.src.store[w.fid].update(modifiedTime="2098-01-01T00:00:00Z", description="signed twice")
    (found,) = w.check()["differences"]
    assert known_issues.classify("drive", found) == "drive.edited_on_source"
    w.go()
    assert w.check()["differences"] == [] and w.there["description"] == "signed twice"


def test_a_star_in_a_shared_drive_is_one_persons_own():
    one = {"name": "a", "mimeType": "application/pdf", "driveId": "D", "starred": True}
    assert compare_drive_file(one, {**one, "starred": False}, "/", "/") == []
    assert compare_drive_file({**one, "driveId": None}, {**one, "starred": False}, "/", "/") == ["setting not carried: the star"]
    box, grey = {"name": "b", "mimeType": "application/vnd.google-apps.folder", "folderColorRgb": "#f83a22"}, {"folderColorRgb": "#8f8f8f"}
    assert compare_drive_file({**box, "driveId": "D"}, {**box, **grey}, "/", "/") == []
    assert compare_drive_file({**box, **grey}, box, "/", "/") == []      # coloured in the new account alone
    assert compare_drive_file(box, {**box, **grey}, "/", "/") == ["setting not carried: the folder colour"]


def test_a_file_closed_to_its_editors_arrives_closed_and_opens_again(w):
    """Its owner may switch off downloading, printing and copying for editors too. It arrived closed for viewers only, and
    nothing said so (lesson 270)."""
    old, new = w.src.store[w.fid], w.there
    both = lambda m: (bool(m.get("copyRequiresWriterPermission")), bool(m.get("editorsBanned")))      # noqa: E731
    doc = w.src.add_native("Plan")
    w.src.store[doc].update(editorsBanned=True)
    old.update(editorsBanned=True, modifiedTime="2031-01-01T00:00:00Z")
    w.go()
    there = w.tgt.store[w.copy(doc)]
    assert both(new) == both(there) == (True, True) and there["modifiedTime"] == w.src.store[doc]["modifiedTime"]
    assert w.check()["differences"] == []
    there.update(editorsBanned=False, copyRequiresWriterPermission=False)
    (found,) = w.check()["differences"]
    assert found["diffs"] == [f"setting not carried: {SETTING_TEXT[k]}" for k in ("copyRequiresWriterPermission", "downloadRestrictions")]
    assert known_issues.classify("drive", found) == "drive.settings"
    assert w.repair({"differences": [found]})["errors"] == [] and both(there) == (True, True) and w.check()["differences"] == []
    w.src.store[doc].update(editorsBanned=False, copyRequiresWriterPermission=True)      # its viewers still may not
    w.go()
    assert both(there) == (True, False)
    w.src.store[doc].update(copyRequiresWriterPermission=False)
    w.go()
    assert both(there) == (False, False) and w.check()["differences"] == []


def test_a_ban_google_refuses_is_on_record_and_costs_nothing_else(w, monkeypatch):
    real = type(w.tgt.files())._update

    def refuse(self, body=None, **kw):
        if "downloadRestrictions" in (body or {}):
            raise http_error(403, "insufficientFilePermissions", "not for this file")
        return real(self, body=body, **kw)
    monkeypatch.setattr(type(w.tgt.files()), "_update", refuse)
    fid = w.src.add_binary("x.pdf", data=b"x", mtime="2020-02-02T00:00:00Z")
    w.src.store[fid].update(editorsBanned=True)
    w.go()
    there = w.tgt.store[w.copy(fid)]
    assert there["modifiedTime"] == "2020-02-02T00:00:00Z" and there["copyRequiresWriterPermission"]
    assert w.db.get_audit(SRC_USER, fid, "carried")["error_message"].startswith("downloadRestrictions: ")
    assert [x["diffs"] for x in w.check()["differences"]] == [["setting not carried: editors may not download, print or copy it"]]


def test_a_shortcut_has_no_sharing_rule_of_its_own():
    """Google says no to all of them for a shortcut (read live, 1 Jan 2027)."""
    link = {"mimeType": "application/vnd.google-apps.shortcut", "writersCanShare": False, "copyRequiresWriterPermission": True}
    assert setting_diffs(link, {"mimeType": link["mimeType"]}) == []


def test_the_check_asks_google_for_every_setting_it_compares():
    """And before the people: a file whose list of people cannot be read is asked for again up to there."""
    asked = {f.split("(")[0] for f in DRIVE_META_FIELDS.split(",permissions(", 1)[0].split(",")}
    assert {*_LOOKS, LIMITED, "driveId", "contentRestrictions"} <= asked
    assert set(SETTING_TEXT) == {*_LOOKS, LIMITED, "lock"}
