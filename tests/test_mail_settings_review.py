"""Bugs the 27 Dec 2026 code review found around the mail copy (lesson 166)."""
from types import SimpleNamespace as NS

import pytest

import finding_repairs as F
from gmail_engine import GmailMigrator
from mirror import Cycle
from tests.conftest import SRC_USER, TGT_USER


class _Settings:
    def __init__(self, **answers):
        self.answers, self.sent = answers, []

    def users(self):
        return self

    settings = users

    def __getattr__(self, name):
        if name.startswith("get"):
            return lambda **kw: NS(execute=lambda: self.answers.get(name, {}))
        if name.startswith("update"):
            return lambda userId, body: NS(execute=lambda: self.sent.append((name, body)) or body)
        if name == "forwardingAddresses":
            return lambda: NS(list=lambda **kw: NS(execute=lambda: {}))
        raise AttributeError(name)


def _mail(db, settings, src, tgt):
    m = object.__new__(GmailMigrator)
    m.db, m.settings, m.source_user, m.target_user, m.stats = db, settings, SRC_USER, TGT_USER, {}
    m._thread = None
    m._retry = lambda fn, **kw: fn()
    return m, src, tgt


@pytest.fixture
def pair(monkeypatch, db, settings, identity):
    def make(src, tgt):
        m, _, _ = _mail(db, settings, src, tgt)
        monkeypatch.setattr(GmailMigrator, "src", property(lambda self: src), raising=False)
        monkeypatch.setattr(GmailMigrator, "tgt", property(lambda self: tgt), raising=False)
        return m
    return make


def test_auto_forwarding_goes_to_the_colleagues_new_address(pair):
    src = _Settings(getAutoForwarding={"enabled": True, "emailAddress": SRC_USER, "disposition": "leaveInInbox"})
    tgt = _Settings()
    pair(src, tgt)._migrate_forwarding()
    assert tgt.sent == [("updateAutoForwarding", {"enabled": True, "emailAddress": TGT_USER, "disposition": "leaveInInbox"})]


def test_a_reply_switched_off_on_the_source_goes_off_on_the_copy_and_only_ours(pair):
    text = {"responseSubject": "Away", "responseBodyPlainText": "Back Monday"}
    src, tgt = _Settings(getVacation={"enableAutoReply": False, **text}), _Settings(getVacation={"enableAutoReply": True, **text})
    pair(src, tgt)._migrate_vacation()
    assert tgt.sent == [("updateVacation", {"enableAutoReply": False, **text})]
    theirs = _Settings(getVacation={"enableAutoReply": True, "responseSubject": "My own"})
    pair(src, theirs)._migrate_vacation()
    assert theirs.sent == []


def test_one_missing_draft_does_not_copy_the_mail(auth, db, settings, identity):
    settings.source_read_only = True
    src = auth.source_gmail(SRC_USER)
    src.add_message(b"Message-ID: <m@t>\r\nSubject: s\r\n\r\nthe import's to move")
    did = src.add_draft(b"Subject: d\r\n\r\ndraft")
    db.record_mapping(SRC_USER, did, "gone", "draft")
    out = F.recopy_gone_items(auth, db, settings, SRC_USER, {"gmail": {"missing": [
        {"source": did, "target": "gone", "why": "draft not on the target"}]}})
    assert out["recopied"] == ["drafts"] and out["changed"] == 1
    assert db.get_target_id(SRC_USER, did, "draft") != "gone"
    assert not db.conn.execute("SELECT 1 FROM id_mapping WHERE type='message'").fetchone()


def test_a_chat_line_does_not_stop_the_mirrors_mail(auth, db, settings, identity, monkeypatch):
    c = Cycle(auth, db, settings)
    history = {"historyId": "9", "history": [{"messagesAdded": [{"message": {"id": "chat1", "labelIds": ["CHAT"]}}]}]}
    gm = NS(src=NS(users=lambda: NS(history=lambda: NS(list=lambda **kw: NS(execute=lambda: history)))),
            _migrate_one_message=lambda ref: db.log_audit(SRC_USER, ref["id"], "message", "SKIPPED_CHAT"))
    monkeypatch.setattr("mirror.shutdown_requested", lambda: False)
    c._gmail_history(gm, SRC_USER, TGT_USER, "5")
    assert db.mirror_marker(SRC_USER, "gmail") == "9"
    gm._migrate_one_message = lambda ref: None                          # nothing recorded: still owed
    history["history"][0]["messagesAdded"][0]["message"]["id"] = "lost"
    with pytest.raises(RuntimeError, match="cursor retained"):
        c._gmail_history(gm, SRC_USER, TGT_USER, "9")
