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
