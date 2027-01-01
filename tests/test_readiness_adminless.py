"""An adminless source is ready when someone has signed in, not when an admin is set."""
import json
from types import SimpleNamespace

import pytest
from google.auth.exceptions import RefreshError

import readiness


@pytest.fixture
def google(monkeypatch):
    """What Google answers when a kept sign-in is used: nothing while it works."""
    answers = {}

    def refresh(self, request):
        if self.refresh_token in answers:
            raise answers[self.refresh_token]
    monkeypatch.setattr("google.oauth2.credentials.Credentials.refresh", refresh)
    return answers


def test_adminless_source_is_ready_on_a_sign_in_that_works(tmp_path, monkeypatch, google):
    asked = []
    monkeypatch.setattr(readiness, "app_services", lambda s, people: asked.append(people) or [])
    s = SimpleNamespace(source_domain="src.example", source_admin="", source_auth="user", user_token_dir=str(tmp_path))

    def says():
        row = readiness.check(s, "source", "migrate", gate=True)["checks"][-1]
        return row["ok"], row["detail"]
    assert says() == (False, "nobody has signed in yet: send each person their link")
    for who in ("ann@src.example", "ben@src.example", "x@other.example"):
        (tmp_path / f"{who}.json").write_text(json.dumps({"refresh_token": who}))
    assert says() == (True, "2 of 2 signed in and working")
    google["ben@src.example"] = RefreshError("invalid_grant")      # one person's stops nobody else's
    gone = "Google no longer accepts the sign-in of "
    assert says() == (True, f"1 of 2 signed in and working. {gone}ben@src.example: send their link again")
    assert asked[-1] == ["ann@src.example"]
    google["ann@src.example"] = OSError("no network")
    assert says()[0] is None                                       # not known: the run goes on (readiness.gate)
    google["ann@src.example"] = RefreshError("invalid_client")     # the app itself is gone (lesson 274)
    assert says() == (False, f"0 of 2 signed in and working. {gone}ben@src.example, ann@src.example: send their link again")


OFF = ('<HttpError 403 when requesting https://gmail.googleapis.com/gmail/v1/users/me/profile?alt=json returned "Gmail API has not been '
       'used in project 42 before or it is disabled. Enable it by visiting https://console.developers.google.com/apis/api/'
       'gmail.googleapis.com/overview?project=42 then retry.". Details: "[]">')
NO_SUCH = '<HttpError 404 when requesting https://docs.googleapis.com/v1/documents/bitport?alt=json returned "Requested entity was not found.">'


class Google:
    """Any API as `who`: `says(api, who)` is what its call raises, or None when it answers."""

    def __init__(self, says, api="", who=""):
        self.says, self.name, self.who = says, api, who

    def api(self, tenant, name, who):
        assert tenant == "source"
        return Google(self.says, name, who)

    def __getattr__(self, _):
        return lambda **k: self

    def execute(self):
        if said := self.says(self.name, self.who):
            raise RuntimeError(said)
        return {}


def _says(services):
    return {r["name"].removeprefix("service: "): (r["ok"], r["detail"]) for r in services}


def test_a_google_service_nobody_switched_on_is_named_before_the_start():
    """A person makes the sign-in app's Cloud project by hand on this route, so a service can be forgotten there: it failed
    for everybody, hours into the run (lesson 234)."""
    def says(api, who):
        return OFF if api == "gmail" else NO_SUCH if api in ("docs", "sheets", "slides", "forms") else None
    got = _says(readiness.app_services(None, ["ann@old.example"], Google(says)))
    assert got["Gmail"][0] is False
    assert "Open https://console.developers.google.com/apis/api/gmail.googleapis.com/overview?project=42 and press Enable" in got["Gmail"][1]
    assert {n for n, (ok, _) in got.items() if ok} == {"Drive", "Calendar", "Contacts", "Tasks", "Docs", "Sheets", "Slides", "Forms", "Groups"}


def test_groups_switched_off_are_said_and_stop_nothing(tmp_path, monkeypatch, google):
    (tmp_path / "ann@src.example.json").write_text(json.dumps({}))
    s = SimpleNamespace(source_domain="src.example", source_admin="", source_auth="user", user_token_dir=str(tmp_path))
    for off, ok in (("Groups", None), ("Gmail", False)):
        monkeypatch.setattr(readiness, "app_services", lambda s, people: [readiness._row(f"service: {off}", False, "switched off")])
        assert readiness.check(s, "source", "migrate", gate=True)["checks"][-1] == {
            "name": f"service: {off}", "ok": ok, "detail": "switched off"}


def test_one_persons_trouble_says_nothing_about_the_service():
    def says(api, who):
        return "<HttpError 403 ... notACalendarUser" if api == "calendar" and who.startswith("ann") else (
            "invalid_grant: Token has been expired or revoked" if api == "tasks" else NO_SUCH if api == "docs" else None)
    got = _says(readiness.app_services(None, ["ann@old.example", "bob@old.example"], Google(says)))
    assert got["Calendar"][0] is True                                                      # bob has one
    assert got["Tasks"][0] is None                                                         # nobody could say: no reason to refuse
    assert readiness.app_services(None, [], Google(says)) == []
