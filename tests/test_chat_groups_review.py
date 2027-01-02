"""Chat and Groups, read end to end on 27 Dec 2026 (lessons 176-179)."""
import pytest

import groups_engine
from tests.conftest import SRC_USER, TGT_USER
from tests.test_chat import _seed_conversation, chat_migrator  # noqa: F401
from tests.test_groups_engine import _DB, _Svc, _mig


def _again(auth, db, settings):
    import chat_engine
    settings.sample_limit = None
    m = chat_engine.ChatMigrator(auth, db, settings, SRC_USER, TGT_USER)
    m.run()
    return m


def _target(auth):
    tgt = auth.target_chat(TGT_USER)
    (space,) = tgt.space_store.values()
    return space, [m["text"] for m in tgt.message_store[space["name"]]]


def test_a_killed_space_is_filled_and_released_by_the_next_run(chat_migrator, auth, db, settings, monkeypatch):  # noqa: F811
    _seed_conversation(auth, db)

    def killed(*a, **k):
        raise KeyboardInterrupt
    monkeypatch.setattr(chat_migrator, "_replay_messages", killed)
    with pytest.raises(KeyboardInterrupt):
        chat_migrator.run()
    assert _target(auth)[0]["importMode"] is True          # hidden from every member

    _again(auth, db, settings)
    space, texts = _target(auth)
    assert space["importMode"] is False and len(texts) == 3


def test_messages_unread_in_a_failed_space_are_copied_before_it_is_released(chat_migrator, auth, db, settings,  # noqa: F811
                                                                            monkeypatch):
    space = _seed_conversation(auth, db)
    real = chat_migrator._iter_messages
    calls = []

    def broken(name):
        calls.append(name)
        for i, m in enumerate(real(name)):
            if i == 1 and len(calls) > 1:                  # the first call only dates the space
                raise RuntimeError("503 for good")
            yield m
    monkeypatch.setattr(chat_migrator, "_iter_messages", broken)
    chat_migrator.run()
    assert db.get_audit(SRC_USER, space, "chat_space")["status"] == "FAILED"

    _again(auth, db, settings)
    got, texts = _target(auth)
    assert got["importMode"] is False and len(texts) == 3 and len(set(texts)) == 3


def test_a_sample_does_not_release_a_space_it_only_started(auth, db, settings, identity):
    """The quick check copied a slice and recorded the space as done: the full run never copied the rest."""
    import chat_engine
    settings.migrate_chat, settings.sample_limit = True, 1
    _seed_conversation(auth, db)
    chat_engine.ChatMigrator(auth, db, settings, SRC_USER, TGT_USER).run()
    _again(auth, db, settings)
    space, texts = _target(auth)
    assert space["importMode"] is False and len(texts) == 3


def test_a_completion_whose_answer_was_lost_is_not_a_failure(chat_migrator, auth, db, settings):  # noqa: F811
    space = _seed_conversation(auth, db)
    chat_migrator.run()
    db.log_audit(SRC_USER, space, "chat_space", "FAILED", "completeImport failed: timed out")
    assert _again(auth, db, settings).stats["failed"] == 0
    assert db.get_audit(SRC_USER, space, "chat_space")["status"] == "SUCCESS"


def test_a_dry_run_leaves_a_half_done_space_alone(chat_migrator, auth, db, settings):  # noqa: F811
    space = _seed_conversation(auth, db)
    chat_migrator.run()
    db.log_audit(SRC_USER, space, "chat_space", "FAILED", "x")
    settings.dry_run = True
    before = auth.target_chat(TGT_USER).call_count("spaces.completeImport")
    _again(auth, db, settings)
    assert auth.target_chat(TGT_USER).call_count("spaces.completeImport") == before


def test_members_that_could_not_be_listed_are_added_by_the_next_run(chat_migrator, auth, db, settings,  # noqa: F811
                                                                    monkeypatch):
    from db import bulk_seed_identities
    bulk_seed_identities(db, [("bob@tenanta.com", "bob@tenantb.com")])
    src = auth.source_chat(SRC_USER)
    space = src.add_space("Team", members=[SRC_USER, "bob@tenanta.com"])
    src.add_chat_message(space, "hello", SRC_USER)

    def refused(*a):
        raise RuntimeError("503")
    monkeypatch.setattr(chat_migrator, "_iter_members", refused)
    chat_migrator.run()
    assert chat_migrator.stats["failed"] == 1

    _again(auth, db, settings)
    tgt = auth.target_chat(TGT_USER)
    names = {m["member"]["name"] for ms in tgt.member_store.values() for m in ms}
    assert "users/bob@tenantb.com" in names
    assert db.get_audit(SRC_USER, space, "chat_member")["status"] == "SUCCESS"


class _Groups(_Svc):
    unreadable = False

    def list(self, customer=None, groupKey=None, **k):
        if groupKey and self.unreadable:
            raise RuntimeError("503")
        return super().list(customer=customer, groupKey=groupKey)

    def insert(self, body=None, groupKey=None):
        if groupKey and any(m["email"] == body["email"] for m in self._members.get(groupKey, [])):
            raise RuntimeError("HTTP 409 (duplicate): Member already exists.")
        return super().insert(body=body, groupKey=groupKey)

    def patch(self, groupKey=None, memberKey=None, body=None):
        def run(_=None):
            for m in self._members[groupKey]:
                if m["email"] == memberKey:
                    m.update(body)
        return type("R", (), {"execute": run})()


def _run(settings, src_groups, src_members, tgt_groups=(), tgt_members=None, ids=None, unreadable=False):
    settings.source_domain, settings.target_domain = "source.test", "target.test"
    tgt = _Groups(groups={"list": [{"email": e} for e in tgt_groups]}, members=tgt_members or {})
    tgt.unreadable = unreadable
    db = _DB(ids or {})
    m = _mig(settings, db, _Svc(groups={"list": [{"email": e} for e in src_groups]}, members=src_members), tgt)
    return m.migrate(), tgt, db


def _user(email, role="MEMBER"):
    return {"email": email, "role": role, "type": "USER"}


A = {"a@source.test": "a@target.test"}


def test_same_named_groups_on_two_domains_are_never_merged(settings):
    settings.dry_run = False
    ids = {**A, "b@other.test": "b@target.test"}
    stats, tgt, db = _run(settings, ["sales@other.test", "sales@source.test"],
                          {"sales@source.test": [_user("a@source.test")], "sales@other.test": [_user("b@other.test")]},
                          ids=ids)
    assert [m["email"] for m in tgt._members["sales@target.test"]] == ["a@target.test"]
    assert stats["failed"] == 1 and ("sales@other.test", "group", "FAILED") in [a[:3] for a in db.audits]


def test_a_member_promoted_at_the_source_is_promoted_and_nobody_is_demoted(settings):
    settings.dry_run = False
    _, tgt, _ = _run(settings, ["eng@source.test"],
                     {"eng@source.test": [_user("a@source.test", "OWNER"), _user("c@source.test")]}, ["eng@target.test"],
                     {"eng@target.test": [_user("a@target.test"), _user("c@target.test", "MANAGER")]},
                     {**A, "c@source.test": "c@target.test"})
    assert [m["role"] for m in tgt._members["eng@target.test"]] == ["OWNER", "MANAGER"]


def test_an_existing_member_is_not_a_failure_when_the_list_cannot_be_read(settings):
    settings.dry_run = False
    stats, _, db = _run(settings, ["eng@source.test"], {"eng@source.test": [_user("a@source.test")]},
                        ["eng@target.test"], {"eng@target.test": [_user("a@target.test")]}, A, unreadable=True)
    assert stats["failed"] == 0 and "FAILED" not in db.statuses()


def test_a_group_that_landed_after_a_reported_failure_clears_it(settings):
    settings.dry_run = False
    _, _, db = _run(settings, ["eng@source.test"], {"eng@source.test": []}, ["eng@target.test"])
    assert ("eng@source.test", "group", "SUCCESS") in [a[:3] for a in db.audits]


def test_everyone_in_the_organisation_is_named(settings):
    settings.dry_run = False
    _, _, db = _run(settings, ["all@source.test"], {"all@source.test": [{"id": "C01", "type": "CUSTOMER"}]})
    assert "SKIPPED_WHOLE_ORGANISATION" in db.statuses()


def test_a_dry_run_records_nothing_for_an_existing_group(settings):
    settings.dry_run = True
    _, _, db = _run(settings, ["eng@source.test"], {"eng@source.test": [_user("a@source.test")]},
                    ["eng@target.test"], {"eng@target.test": [_user("a@target.test")]}, A)
    assert db.mappings == [] and groups_engine.LEDGER_USER
