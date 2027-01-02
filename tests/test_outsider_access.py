"""outsider_access: the source user grants their new account access to outsiders' shares -- the one extra write the
source guard allows, and only in its exact shape (operator, 11 Dec 2026)."""
import json

import pytest

import auth
import outsider_access

URI = "https://www.googleapis.com/drive/v3/files/F1/permissions?sendNotificationEmail=false&supportsAllDrives=true&fields=id&alt=json"


@pytest.fixture
def grants(monkeypatch):
    monkeypatch.setattr(auth, "_GRANT_DOMAINS", set())
    auth.allow_grants_to("t.example")
    return auth._GRANT_DOMAINS


def body(**kw):
    return json.dumps({"type": "user", "role": "reader", "emailAddress": "ann@t.example", **kw}).encode()


def test_the_exact_grant_passes(grants):
    auth.check_source_request("POST", URI, body())
    auth.check_source_request("POST", URI, body(role="writer"))


@pytest.mark.parametrize("uri,payload", [
    (URI, body(role="owner")),                                   # never ownership
    (URI, body(role="organizer")),
    (URI, body(emailAddress="ann@elsewhere.example")),            # only the allowed target domain
    (URI, body(type="anyone")),                                   # never a link share
    (URI.replace("sendNotificationEmail=false", "sendNotificationEmail=true"), body()),   # never an email
    (URI.replace("sendNotificationEmail=false&", ""), body()),
    (URI + "&transferOwnership=true", body()),
    (URI, json.dumps({"type": "user", "role": "reader", "emailAddress": "ann@t.example", "expirationTime": "x"}).encode()),
])
def test_anything_else_is_refused(grants, uri, payload):
    with pytest.raises(auth.SourceWriteRefused):
        auth.check_source_request("POST", uri, payload)


def test_without_allow_grants_to_nothing_passes(monkeypatch):
    monkeypatch.setattr(auth, "_GRANT_DOMAINS", set())
    with pytest.raises(auth.SourceWriteRefused):
        auth.check_source_request("POST", URI, body())


def test_a_government_domain_is_never_allowed(monkeypatch):
    monkeypatch.setattr(auth, "_GRANT_DOMAINS", set())
    with pytest.raises(auth.SourceWriteRefused):
        auth.allow_grants_to("ward1.gov.np")


class _Files:
    def __init__(self, files):
        self.files = files

    def list(self, **kw):
        return type("R", (), {"execute": lambda s: {"files": self.files}})()


class _Drive:
    def __init__(self, files):
        self._f = _Files(files)

    def files(self):
        return self._f


def test_only_top_level_outsider_items_are_picked():
    out = {"emailAddress": "x@gmail.com"}
    files = [
        {"id": "top", "owners": [out], "parents": ["not-visible"]},
        {"id": "child", "owners": [out], "parents": ["top"]},                       # covered by top's grant
        {"id": "colleague", "owners": [{"emailAddress": "bo@s.example"}]},          # migrated by its owner
        {"id": "ours", "owners": [{"emailAddress": "bo@t.example"}]},               # a copy on the target
        {"id": "org-drive", "driveId": "D1"},                                       # the org's own shared drive
        {"id": "other-drive", "driveId": "D9"},                                     # another org's: theirs
    ]
    picked = {f["id"] for f in outsider_access.outsider_items(_Drive(files), "s.example", "t.example", {"D1"})}
    assert picked == {"top", "other-drive"}


def test_role_follows_the_source_users_own():
    assert outsider_access.role_of({"capabilities": {"canEdit": True}}) == "writer"
    assert outsider_access.role_of({"capabilities": {"canComment": True}}) == "commenter"
    assert outsider_access.role_of({}) == "reader"


def _item(i, share):
    return {"id": i, "capabilities": {"canShare": share}}


def test_plan_grants_what_can_be_shared_and_copies_the_rest_smallest_first_while_it_fits():
    tops = [_item("g", True), _item("big", False), _item("small", False), _item("mid", False)]
    sizes = {"g": 10**12, "big": 300, "small": 10, "mid": 50}
    grant, link, copy, owed = outsider_access.plan(tops, sizes, grants_allowed=True, free_bytes=100)
    assert [f["id"] for f in grant] == ["g"]                       # a grant costs no storage, whatever its size
    assert [f["id"] for f in copy] == ["small", "mid"]
    assert [f["id"] for f in owed] == ["big"]


def test_plan_without_grants_copies_everything_that_fits():
    grant, link, copy, owed = outsider_access.plan([_item("a", True)], {"a": 5}, grants_allowed=False, free_bytes=10)
    assert not grant and [f["id"] for f in copy] == ["a"] and not owed


def test_plan_leaves_what_is_already_done():
    grant, link, copy, owed = outsider_access.plan([_item("a", True), _item("b", False)], {}, True, 0, done={"a", "b"})
    assert not (grant or link or copy or owed)


def test_subtree_bytes_sums_a_folders_contents():
    items = {"top": {"id": "top"}, "x": {"id": "x", "parents": ["top"], "size": "7"},
             "sub": {"id": "sub", "parents": ["top"]}, "y": {"id": "y", "parents": ["sub"], "size": "3"}}
    assert outsider_access.subtree_bytes(items, ["top"]) == {"top": 10}


def test_plan_links_what_the_new_account_can_already_open_instead_of_copying_it():
    """designzgenius.com: sonamgears@gmail.com's 223 GB folder, view-only for the user, opens by link for the new one."""
    tops = [_item("pictures", False), _item("small", False)]
    grant, link, copy, owed = outsider_access.plan(tops, {"pictures": 223 * 10**9, "small": 1}, True, 10,
                                                   opens={"pictures"})
    assert [f["id"] for f in link] == ["pictures"] and [f["id"] for f in copy] == ["small"] and not owed


def test_redundant_copies_are_only_those_the_new_account_reaches_and_no_link_points_at():
    items = {"pics": {"id": "pics"}, "p1": {"id": "p1", "parents": ["pics"]},
             "view": {"id": "view"}, "v1": {"id": "v1", "parents": ["view"]},
             "linked": {"id": "linked"}, "l1": {"id": "l1", "parents": ["linked"]}}
    mapped = {"pics": "T-pics", "p1": "T-p1", "v1": "T-v1", "linked": "T-l", "l1": "T-l1", "ownfile": "T-own"}
    out = outsider_access.redundant_copies(items, ["pics", "view", "linked"], reachable={"pics", "linked"},
                                           mapped=mapped, protected={"l1"})
    assert out == {"pics": ["T-pics", "T-p1"], "linked": ["T-l"]}   # view: not reachable; l1's copy is linked from mail
