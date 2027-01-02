"""Creating the run's target accounts, live on account 3 (2026-11-02): a 409 for an account another
run had just made was logged as a failure, and a profile written straight after a create answered
412 "User creation is not complete" and was given up."""
import httplib2
import pytest
from googleapiclient.errors import HttpError

import provision
import user_profiles as U
from tests.test_profile_read_back_waits import _Dir, _R, _run


def _err(status, msg):
    return HttpError(httplib2.Response({"status": status}), ('{"error":{"message":"%s"}}' % msg).encode())


class _Directory:
    """users().get answers 404 first (not there yet), then whatever `later` says; insert raises 409."""
    def __init__(self, later_exists):
        self.later_exists, self.gets = later_exists, 0

    def users(self):
        return self

    def get(self, userKey, **k):
        self.gets += 1
        exists = self.gets > 1 and self.later_exists

        class R:
            def execute(_):
                if not exists:
                    raise _err(404, "Resource Not Found: userKey")
                return {"primaryEmail": userKey}
        return R()

    def insert(self, body):
        class R:
            def execute(_):
                raise _err(409, "Entity Already Exists")
        return R()


def test_a_409_for_an_account_that_is_there_is_existing_not_failed():
    out = provision.ensure_users(_Directory(later_exists=True), ["ward9@t.example"])
    assert out["existing"] == ["ward9@t.example"] and out["failed"] == []


def test_a_409_for_a_conflicting_alias_is_still_a_failure():
    out = provision.ensure_users(_Directory(later_exists=False), ["ward9@t.example"])
    assert out["existing"] == [] and "409" in out["failed"][0][1]


def test_a_profile_write_waits_for_google_to_finish_creating_the_account(db, settings, monkeypatch):
    slept = []
    monkeypatch.setattr(U, "_sleep", slept.append)
    refusals = {"n": 2}
    real = _R.execute

    def execute(self, num_retries=0):
        if self.headers.get("If-Match") and refusals["n"]:
            refusals["n"] -= 1
            raise _err(412, "User creation is not complete.")
        return real(self, num_retries)
    monkeypatch.setattr(_R, "execute", execute)
    row = _run(db, settings, stale_reads=0)
    assert row["status"] == "UPDATED", row
    assert slept[:2] == list(U.CREATION_PAUSES[:2])


def test_a_412_that_is_not_about_creation_still_fails_at_once(db, settings, monkeypatch):
    slept = []
    monkeypatch.setattr(U, "_sleep", slept.append)

    def execute(self, num_retries=0):
        if self.headers.get("If-Match"):
            raise _err(412, "Precondition Failed")
        return self.value
    monkeypatch.setattr(_R, "execute", execute)
    row = _run(db, settings, stale_reads=0)
    assert row["status"] == "ERROR" and not any(p in slept for p in U.CREATION_PAUSES[1:])


def test_no_second_account_for_a_person_not_renamed_yet(db, settings, monkeypatch):
    """After a domain switch each person is given their new address by hand. Until then their account has the old one,
    and a run that found nobody under the new one made another account: a seat, and the rename refused (lesson 206)."""
    import domain_guard
    from db import bulk_seed_identities
    from tests.test_profile_read_back_waits import _Auth, _Dir
    settings.source_domain, settings.target_domain, settings.account_id = "old.x.example", "x.example", 7
    monkeypatch.setattr(domain_guard, "renames", lambda: [
        {"account_id": 7, "side": side, "from_domain": frm, "to_domain": to, "applied_at": "2026-12-29T10:00:00Z"}
        for side, frm, to in (("source", "x.example", "old.x.example"), ("target", "new.x.example", "x.example"))])
    pairs = [(f"{u}@old.x.example", f"{u}@x.example") for u in ("late", "joiner")]
    bulk_seed_identities(db, pairs)
    users = {e: {"id": e, "primaryEmail": e, "name": {"givenName": "A", "familyName": "B"}}
             for e in ("late@old.x.example", "joiner@old.x.example", "late@new.x.example")}
    d = _Dir(users, stale_reads=0)
    real_get = d.get

    def get(userKey, **k):
        if userKey not in users:
            raise _err(404, "Resource Not Found: userKey")
        return real_get(userKey, **k)
    d.get = get
    made = []

    def insert(body):
        made.append(body["primaryEmail"])
        users[body["primaryEmail"]] = {"id": "T1", "etag": "e1", **body}
        return _R({})
    d.insert = insert
    out = U.sync_profiles(_Auth(d), db, settings, pairs, apply=True, create_missing=True, progress=lambda m: None)
    assert made == ["joiner@x.example"]                        # who never had an account there still gets one
    assert [(e, "still late@new.x.example" in why) for e, why in out["failed"]] == [("late@x.example", True)]


def test_a_just_created_account_that_reads_404_is_waited_for(db, settings, monkeypatch):
    """Live, infinexcreation.com (26 Dec 2026): both new accounts read 404 0.8 s after their create, which made
    them profile failures and kept them out of the run's licensing (lesson 113). The read-back waits now."""
    from tests.test_profile_read_back_waits import _Auth, _Dir
    from db import bulk_seed_identities
    slept = []
    monkeypatch.setattr(U, "_sleep", slept.append)
    settings.source_domain, settings.target_domain = "src.example", "tgt.example"
    bulk_seed_identities(db, [("new@src.example", "new@tgt.example")])
    users = {"new@src.example": {"id": "S1", "primaryEmail": "new@src.example",
                                 "name": {"givenName": "New", "familyName": "Person"}}}
    d = _Dir(users, stale_reads=0)
    misses = {"n": 2}
    real_get = d.get

    def get(userKey, **k):
        if userKey == "new@tgt.example" and misses["n"]:
            misses["n"] -= 1
            raise _err(404, "Resource Not Found: userKey")
        return real_get(userKey, **k)
    d.get = get

    def ensure_users(writer, emails, profiles=None, require_profiles=False):
        for e in emails:
            users[e] = {"id": "T1", "primaryEmail": e, "etag": "e1", **profiles[e]}
        return {"created": [(e, "made") for e in emails], "existing": [], "failed": []}
    monkeypatch.setattr(provision, "ensure_users", ensure_users)
    out = U.sync_profiles(_Auth(d), db, settings, [("new@src.example", "new@tgt.example")], apply=True,
                          create_missing=True, progress=lambda m: None)
    assert out["failed"] == [] and [e for e, _ in out["created"]] == ["new@tgt.example"]
    assert slept[:2] == list(U.CREATION_PAUSES[:2])
