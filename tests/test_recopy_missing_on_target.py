"""Mapped copies that vanished from the target are copied again, not skipped as migrated. Live
(account 3, 2026-11-02): an earlier benchmark emptied audit@t, the ledger still mapped all 106 files,
and the run copied nothing, failing audit@ with 106 'missing'."""
from types import SimpleNamespace

import httplib2
from googleapiclient.errors import HttpError

import main
import migration_checks as C
from tests.conftest import SRC_USER, TGT_USER


def _err(status):
    return HttpError(httplib2.Response({"status": status}), b'{"error":{"message":"x"}}')


class _Drive:
    def __init__(self, answers):
        self.answers = answers

    def files(self):
        return self

    def get(self, fileId, **k):
        a = self.answers[fileId]
        return SimpleNamespace(execute=lambda: (_ for _ in ()).throw(a) if isinstance(a, Exception) else a)


def test_only_confirmed_gone_mappings_are_forgotten(db):
    forgot = []
    db.forget_mapping = lambda user, sid, kind: forgot.append(sid)
    items = [{"source": "gone", "target": "t1", "type": "file"},
             {"source": "binned", "target": "t2", "type": "file"},
             {"source": "elsewhere", "target": "t3", "type": "file"},
             {"source": "unsure", "target": "t4", "type": "file"}]
    drive = _Drive({"t1": _err(404), "t2": {"id": "t2", "trashed": True},
                    "t3": {"id": "t3", "trashed": False}, "t4": _err(500)})
    assert C.reopen_missing_mappings(db, drive, SRC_USER, items) == 2
    assert forgot == ["gone", "binned"]            # present elsewhere or unsure: never forgotten


def test_a_user_whose_target_was_emptied_is_copied_again_in_the_same_run(auth, db, settings, identity):
    settings.migration_checks_enabled = True
    settings.user_workers = 1
    sd = auth.source_drive(SRC_USER)
    for n in range(3):
        sd.add_binary(f"report-{n}.pdf", data=b"quarterly %d" % n)
    main.run_batch(auth, db, settings, {"drive"}, False, 0)
    td = auth.target_drive(TGT_USER)
    copies = [fid for fid, f in td.store.items() if f.get("name", "").startswith("report-")]
    assert len(copies) == 3
    for fid in copies:                                   # the account is emptied behind the ledger's back
        del td.store[fid]
    db.set_identity_status(SRC_USER, "PENDING")
    db.conn.execute("UPDATE identity_map SET services_done='' WHERE source_email=?", (SRC_USER,))
    db.conn.commit()
    out = main.run_batch(auth, db, settings, {"drive"}, False, 0)
    again = [f for f in td.store.values() if f.get("name", "").startswith("report-")]
    assert len(again) == 3, out
    assert out[0]["status"] == "DONE", out


def test_a_mailbox_emptied_behind_the_ledger_is_inserted_again_in_the_same_run(auth, db, settings, identity):
    """audit@ (account 3, 2026-11-03): 9 mapped messages gone from the target FAILED the user."""
    settings.migration_checks_enabled = True
    settings.user_workers = 1
    src = auth.source_gmail(SRC_USER)
    for n in range(4):
        src.add_message(f"Message-ID: <m{n}@t>\r\nSubject: s{n}\r\n\r\nbody {n}".encode())
    out = main.run_batch(auth, db, settings, {"gmail"}, False, 0)
    tg = auth.target_gmail(TGT_USER)
    assert len(tg.messages) == 4, out
    tg.messages.clear()                                   # the account is emptied
    db.set_identity_status(SRC_USER, "PENDING")
    db.conn.execute("UPDATE identity_map SET services_done='' WHERE source_email=?", (SRC_USER,))
    db.conn.commit()
    out = main.run_batch(auth, db, settings, {"gmail"}, False, 0)
    assert len(tg.messages) == 4 and out[0]["status"] == "DONE", out


def test_a_conversation_is_put_back_as_one_conversation(auth, db, settings, identity):
    """Lesson 209: the ledger still named the dead conversation, so each of its emails landed alone."""
    settings.migration_checks_enabled = True
    settings.user_workers = 1
    src = auth.source_gmail(SRC_USER)
    for n in range(3):
        src.add_message(f"Message-ID: <c{n}@t>\r\nSubject: Re: plan\r\n\r\nbody {n}".encode(), thread_id="conv")
    main.run_batch(auth, db, settings, {"gmail"}, False, 0)
    tg = auth.target_gmail(TGT_USER)
    assert len({m["threadId"] for m in tg.messages.values()}) == 1
    tg.messages.clear()                                   # the account is emptied
    db.set_identity_status(SRC_USER, "PENDING")
    db.conn.execute("UPDATE identity_map SET services_done='' WHERE source_email=?", (SRC_USER,))
    db.conn.commit()
    main.run_batch(auth, db, settings, {"gmail"}, False, 0)
    assert len(tg.messages) == 3
    assert len({m["threadId"] for m in tg.messages.values()}) == 1


def test_a_refusal_that_is_not_a_missing_conversation_keeps_it(auth, db, settings, identity):
    """Google refusing one email in its conversation for another reason does not move the later ones out of it."""
    from tests.fakes import _GmailMessages, http_error
    settings.user_workers = settings.mail_workers = 1
    src = auth.source_gmail(SRC_USER)
    for n in range(3):
        src.add_message(f"Message-ID: <c{n}@t>\r\nSubject: Re: plan\r\n\r\nbody {n}".encode(), thread_id="conv")
    real, refused = _GmailMessages._insert, []

    def insert(self, body, media_body=None, **k):
        if body.get("threadId") and not refused:
            refused.append(body["threadId"])
            raise http_error(400, "invalidArgument", "this email cannot join")
        return real(self, body, media_body, **k)
    _GmailMessages._insert = insert
    try:
        main.run_batch(auth, db, settings, {"gmail"}, False, 0)
    finally:
        _GmailMessages._insert = real
    threads = [m["threadId"] for m in auth.target_gmail(TGT_USER).messages.values()]
    assert len(threads) == 3 and refused
    assert threads.count(refused[0]) == 2                 # the first and the third; only the refused one is alone


def test_only_messages_confirmed_gone_are_forgotten(db):
    from tests.fakes import http_error
    forgot = []
    db.forget_mapping = lambda user, sid, kind: forgot.append((sid, kind))

    class _Msgs:
        def get(self, userId, id, **k):
            answer = {"t1": http_error(404), "t2": {"id": "t2"}, "t3": http_error(500)}[id]
            return SimpleNamespace(execute=lambda: (_ for _ in ()).throw(answer) if isinstance(answer, Exception) else answer)

    class _Gmail:
        def users(self):
            return SimpleNamespace(messages=lambda: _Msgs())
    items = [{"source": "gone", "target": "t1"}, {"source": "there", "target": "t2"}, {"source": "unsure", "target": "t3"}]
    assert C.reopen_missing_messages(db, _Gmail(), SRC_USER, items) == 1
    assert forgot == [("gone", "message")]


def test_a_service_that_later_ran_clean_clears_its_old_failed_row(auth, db, settings, identity):
    """Six stale 'gmail FAILED' rows counted against the DMS hand-off after the mail had finished."""
    settings.user_workers = 1
    auth.source_gmail(SRC_USER).add_message(b"Message-ID: <x@t>\r\nSubject: s\r\n\r\nbody")
    db.log_audit(SRC_USER, SRC_USER, "gmail", "FAILED", "Mail link scan interrupted; DMS handoff not ready")
    main.run_batch(auth, db, settings, {"gmail"}, False, 0)
    assert db.get_audit(SRC_USER, SRC_USER, "gmail")["status"] == "SUCCESS"


def test_a_service_that_failed_again_keeps_its_failed_row(auth, db, settings, identity, monkeypatch):
    import gmail_engine as G
    settings.user_workers = 1
    monkeypatch.setattr(G.GmailMigrator, "run", lambda self, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    main.run_batch(auth, db, settings, {"gmail"}, False, 0)
    assert db.get_audit(SRC_USER, SRC_USER, "gmail")["status"] == "FAILED"


def test_a_draft_gone_from_the_target_is_forgotten_by_its_own_404():
    forgot = []

    class DB:
        def forget_mapping(self, user, sid, kind):
            forgot.append((sid, kind))

    class Drafts:
        def __init__(self, gone):
            self.gone = gone

        def get(self, userId, id, **k):
            err = _err(404) if id in self.gone else None
            return SimpleNamespace(execute=lambda: (_ for _ in ()).throw(err) if err else {"id": id})

    class Gmail:
        def users(self):
            return self

        def drafts(self):
            return Drafts({"d-gone"})

    items = [{"source": "s1", "target": "d-gone", "type": "draft"},
             {"source": "s2", "target": "d-here", "type": "draft"}]
    assert C.reopen_missing_messages(DB(), Gmail(), SRC_USER, items) == 1
    assert forgot == [("s1", "draft")]                 # a draft is forgotten as a draft, never as a message


def test_a_contact_deleted_on_the_target_is_copied_again(auth, db, settings, identity):
    import contacts_engine
    settings.migrate_contacts = True
    src = auth.source_people(SRC_USER)
    src.add_contact("Ada", "ada@example.com")
    m = contacts_engine.ContactsMigrator(auth, db, settings, SRC_USER, TGT_USER)
    m.run()
    tgt = auth.target_people(TGT_USER)
    assert len(tgt.contacts) == 1
    tgt.contacts.clear()                                # the target mailbox was emptied
    stats = contacts_engine.ContactsMigrator(auth, db, settings, SRC_USER, TGT_USER).run()
    assert stats.get("recopied_missing") == 1 and len(tgt.contacts) == 1
