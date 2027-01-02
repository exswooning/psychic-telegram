"""Two source messages may share one target copy only when they are the same email byte for byte."""
import base64
import re
from types import SimpleNamespace

import split_mail


def _gm(raw: bytes):
    class Call:
        def execute(self):
            return {"raw": base64.urlsafe_b64encode(raw).decode().rstrip("=")}
    msgs = SimpleNamespace(get=lambda **kw: Call())
    src = SimpleNamespace(users=lambda: SimpleNamespace(messages=lambda: msgs))
    return SimpleNamespace(src=src, _retry=lambda f: f())


def test_the_same_email_twice_on_the_source_may_share_one_copy():
    raw = b"Message-ID: <twice@seed.test>\r\nSubject: One Message-ID, twice\r\n\r\nsame id\r\n"
    assert split_mail.same_source_email(_gm(raw), "other", base64.urlsafe_b64encode(raw).decode())


def test_copies_that_differ_only_in_gmails_received_stamp_are_one_email():
    a = (b"Received: by 2002:a05:7000::1; Tue, 17 Nov 2026 11:51:21 -0800\r\nMessage-ID: <t@seed.test>\r\n"
         b"Subject: One Message-ID, twice\r\n\r\nsame id\r\n")
    b = a.replace(b"11:51:21", b"11:51:20")
    assert split_mail.same_source_email(_gm(b), "other", base64.urlsafe_b64encode(a).decode())


def test_a_different_email_never_does():
    a = b"Message-ID: <x@seed.test>\r\n\r\none\r\n"
    b = b"Message-ID: <x@seed.test>\r\n\r\ntwo\r\n"
    assert not split_mail.same_source_email(_gm(b), "other", base64.urlsafe_b64encode(a).decode())


def test_only_the_proven_twin_may_share_a_target(tmp_path):
    import pytest
    from db import MigrationDB
    d = MigrationDB(str(tmp_path / "l.db"))
    d.adopt_message_mapping("u@a", "first", "T")
    d.adopt_message_mapping("u@a", "second", "T", shares_with="first")
    with pytest.raises(RuntimeError):
        d.adopt_message_mapping("u@a", "third", "T", shares_with="nobody")


def test_a_twin_adopted_by_a_sibling_worker_after_the_check_still_shares(tmp_path):
    """Both source copies checked at once: the other worker took T after this one found it free (c04, 20 Nov 2026)."""
    import pytest
    from db import MigrationDB
    raw = b"Message-ID: <twice@seed.test>\r\n\r\nsame id\r\n"
    enc = base64.urlsafe_b64encode(raw).decode()
    d = MigrationDB(str(tmp_path / "l.db"))
    assert split_mail.shared_copy(_gm(raw), d, "u@a", "second", "T", enc) is None   # free when checked
    d.adopt_message_mapping("u@a", "first", "T")                                    # the sibling wins
    split_mail.adopt(_gm(raw), d, "u@a", "second", "T", enc, None)
    assert d.get_target_id("u@a", "second", "message") == "T"
    with pytest.raises(RuntimeError):                                               # another email never shares
        split_mail.adopt(_gm(b"Message-ID: <x@seed.test>\r\n\r\nother\r\n"), d, "u@a", "third", "T", enc, None)


def test_two_copies_are_two_even_when_gmail_sends_a_page_token():
    """Gmail tokens a full page with nothing after it: maxResults=2 over two copies read as 'more' (18 Nov 2026)."""
    import split_mail
    pages = {None: {"messages": [{"id": "a"}, {"id": "b"}], "nextPageToken": "t"}, "t": {"messages": []}}

    class Msgs:
        def list(self, userId, q, includeSpamTrash, maxResults, pageToken=None):
            page = dict(pages[pageToken])
            page["messages"] = page["messages"][:maxResults]
            return type("R", (), {"execute": lambda s: page})()

    gm = type("G", (), {"_retry": staticmethod(lambda fn, **k: fn()),
                        "tgt": type("T", (), {"users": lambda s: type("U", (), {"messages": lambda s: Msgs()})()})()})()
    assert [m["id"] for m in split_mail.target_copies(gm, "<x@y>")] == ["a", "b"]


def _draft(subject, sender, body="hello"):
    raw = f"From: {sender}\r\nTo: x@y.test\r\nSubject: {subject}\r\n\r\n{body}\r\n".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _draft_gm(tmp_path, target_drafts, mapped):
    """target_drafts {draft id: (message id, raw)}; mapped = draft ids the ledger knows."""
    from db import MigrationDB
    db = MigrationDB(str(tmp_path / "l.db"))
    for sid, tid in mapped.items():
        db.record_mapping("u@a.test", sid, tid, "draft")
    trashed = []
    drafts = SimpleNamespace(
        list=lambda **kw: SimpleNamespace(execute=lambda: {"drafts": [{"id": i, "message": {"id": m}} for i, (m, _) in target_drafts.items()]}),
        get=lambda **kw: SimpleNamespace(execute=lambda: {"message": {"raw": target_drafts[kw["id"]][1]}}))
    msgs = SimpleNamespace(trash=lambda **kw: SimpleNamespace(execute=lambda: trashed.append(kw["id"]) or {}))
    tgt = SimpleNamespace(users=lambda: SimpleNamespace(drafts=lambda: drafts, messages=lambda: msgs))
    gm = SimpleNamespace(tgt=tgt, _retry=lambda f: f(), limiter=SimpleNamespace(acquire=lambda: None),
                         target_user="u@b.test", settings=SimpleNamespace(dry_run=False, source_domain="a.test", target_domain="b.test"))
    return gm, db, trashed


def test_the_dms_copy_of_a_draft_is_trashed_beside_the_engines(tmp_path):
    gm, db, trashed = _draft_gm(tmp_path, {
        "d-engine": ("m1", _draft("Plan", "U <u@b.test>")), "d-dms": ("m2", _draft("Plan", "u@a.test"))},
        mapped={"src-draft": "d-engine"})
    assert split_mail.trash_dms_drafts(gm, db, "u@a.test") == 1 and trashed == ["m2"]
    note = db.conn.execute("SELECT error_message FROM audit_log WHERE item_type='dms_draft_duplicate'").fetchone()[0]
    assert re.search(r"trashed ([\w-]+)", note).group(1) == "m2", "the verifier matches the MESSAGE id, not the draft id"


def test_a_draft_with_no_engine_twin_is_left_alone(tmp_path):
    gm, db, trashed = _draft_gm(tmp_path, {
        "d-engine": ("m1", _draft("Plan", "U <u@b.test>")), "d-own": ("m3", _draft("Something else", "u@b.test"))},
        mapped={"src-draft": "d-engine"})
    assert split_mail.trash_dms_drafts(gm, db, "u@a.test") == 0 and trashed == []


def test_one_engine_draft_absorbs_one_dms_copy_not_two(tmp_path):
    gm, db, trashed = _draft_gm(tmp_path, {
        "d-engine": ("m1", _draft("Plan", "u@b.test")), "x1": ("m2", _draft("Plan", "u@a.test")), "x2": ("m3", _draft("Plan", "u@a.test"))},
        mapped={"src-draft": "d-engine"})
    assert split_mail.trash_dms_drafts(gm, db, "u@a.test") == 1 and len(trashed) == 1


def test_a_rerun_after_a_reset_inserts_beside_the_previous_runs_own_copy_in_trash(auth, db, settings, identity):
    """The reset trashes the migrated mail; its rewritten copy then differs from the source, and the engine used to stop on it."""
    from tests.conftest import SRC_USER, TGT_USER
    import gmail_engine
    settings.rewrite_drive_links = True
    settings.mail_only_with_links = True
    SRC_FILE, OLD_TGT, NEW_TGT = "1AbCdEfGhIjKlMnOpQrStUvWxYz012345", "1ZyXwVuTsRqPoNmLkJiHgFeDcBa987654", "1QwErTyUiOpAsDfGhJkLzXcVbNm123456"
    db.record_mapping(SRC_USER, SRC_FILE, NEW_TGT, "file")                 # this run's copy of the file
    mail = lambda i: (b"Message-ID: <rerun@seed.test>\r\nFrom: bob@tenanta.com\r\nTo: alice@tenanta.com\r\nDate: Mon, 3 Jun 2019 10:00:00 +0000\r\n"
                      b"Subject: deck\r\n\r\nsee https://drive.google.com/file/d/" + i.encode() + b"/view\r\n")
    auth.source_gmail(SRC_USER).add_message(mail(SRC_FILE), ["INBOX"])
    old = auth.target_gmail(TGT_USER).add_message(mail(OLD_TGT), ["TRASH"])  # the previous run's rewritten copy, trashed by the reset
    gmail_engine.GmailMigrator(auth, db, settings, SRC_USER, TGT_USER).run()
    msgs = auth.target_gmail(TGT_USER).messages
    live = [m for k, m in msgs.items() if "TRASH" not in (m.get("labelIds") or [])]
    assert len(live) == 1 and old in msgs and "TRASH" in msgs[old]["labelIds"]


def test_two_trashed_leftovers_are_not_an_ambiguous_destination(auth, db, settings, identity):
    from tests.conftest import SRC_USER, TGT_USER
    import gmail_engine
    settings.rewrite_drive_links = True
    settings.mail_only_with_links = True
    SRC_FILE, OLD1, OLD2, NEW = ("1AbCdEfGhIjKlMnOpQrStUvWxYz012345", "1ZyXwVuTsRqPoNmLkJiHgFeDcBa987654",
                                 "1MnBvCxZlKjHgFdSaPoIuYtReWq456789", "1QwErTyUiOpAsDfGhJkLzXcVbNm123456")
    db.record_mapping(SRC_USER, SRC_FILE, NEW, "file")
    mail = lambda i: (b"Message-ID: <two@seed.test>\r\nFrom: bob@tenanta.com\r\nTo: alice@tenanta.com\r\nDate: Mon, 3 Jun 2019 10:00:00 +0000\r\n"
                      b"Subject: deck\r\n\r\nsee https://drive.google.com/file/d/" + i.encode() + b"/view\r\n")
    auth.source_gmail(SRC_USER).add_message(mail(SRC_FILE), ["INBOX"])
    for old in (OLD1, OLD2):
        auth.target_gmail(TGT_USER).add_message(mail(old), ["TRASH"])
    gmail_engine.GmailMigrator(auth, db, settings, SRC_USER, TGT_USER).run()
    msgs = auth.target_gmail(TGT_USER).messages
    assert len([m for m in msgs.values() if "TRASH" not in (m.get("labelIds") or [])]) == 1 and len(msgs) == 3


def test_a_trashed_copy_whose_body_was_reencoded_is_still_the_previous_runs_copy(auth, db, settings, identity):
    from tests.conftest import SRC_USER, TGT_USER
    import gmail_engine
    settings.rewrite_drive_links = True
    settings.mail_only_with_links = True
    SRC_FILE, OLD, NEW = "1AbCdEfGhIjKlMnOpQrStUvWxYz012345", "1ZyXwVuTsRqPoNmLkJiHgFeDcBa987654", "1QwErTyUiOpAsDfGhJkLzXcVbNm123456"
    db.record_mapping(SRC_USER, SRC_FILE, NEW, "file")
    head = (b"Message-ID: <enc@seed.test>\r\nFrom: bob@tenanta.com\r\nTo: alice@tenanta.com\r\nDate: Mon, 3 Jun 2019 10:00:00 +0000\r\n"
            b"Subject: deck\r\n")
    auth.source_gmail(SRC_USER).add_message(
        head + b"Content-Type: text/html; charset=UTF-8\r\nContent-Transfer-Encoding: 7bit\r\n\r\n<a href=\"https://drive.google.com/file/d/"
        + SRC_FILE.encode() + b"/view\">x</a>\r\n", ["INBOX"])
    import base64
    body = base64.b64encode(b"<a href=\"https://drive.google.com/file/d/" + OLD.encode() + b"/view\">x</a>").decode()
    auth.target_gmail(TGT_USER).add_message(
        head + b'Content-Type: text/html; charset="utf-8"\r\nContent-Transfer-Encoding: base64\r\n\r\n' + body.encode() + b"\r\n", ["TRASH"])
    gmail_engine.GmailMigrator(auth, db, settings, SRC_USER, TGT_USER).run()
    msgs = auth.target_gmail(TGT_USER).messages
    assert len([m for m in msgs.values() if "TRASH" not in (m.get("labelIds") or [])]) == 1


def _copies_gm(tmp_path, copies):
    """copies {target id: (raw bytes, labels)}"""
    from db import MigrationDB
    db = MigrationDB(str(tmp_path / "l.db"))
    trashed = []
    enc = lambda r: base64.urlsafe_b64encode(r).decode().rstrip("=")  # noqa: E731

    class Msgs:
        def get(self, userId, id, format):
            raw, labels = copies[id]
            return SimpleNamespace(execute=lambda: {"raw": enc(raw), "labelIds": labels})

        def trash(self, userId, id):
            return SimpleNamespace(execute=lambda: trashed.append(id) or {})
    tgt = SimpleNamespace(users=lambda: SimpleNamespace(messages=lambda: Msgs()))
    # the source holds the email once: copies on the target are not a source repeat to pair
    one = SimpleNamespace(list=lambda **k: SimpleNamespace(execute=lambda: {"messages": [{"id": "s1"}]}))
    src = SimpleNamespace(users=lambda: SimpleNamespace(messages=lambda: one))
    gm = SimpleNamespace(tgt=tgt, src=src, _retry=lambda f, **k: f(), limiter=SimpleNamespace(acquire=lambda: None),
                         target_user="u@b.test", settings=SimpleNamespace(dry_run=False, source_domain="a.test"))
    return gm, db, trashed, enc


def test_two_identical_dms_copies_of_a_spam_email_keep_one(tmp_path, monkeypatch):
    """Each DMS import brought SPAM again; neither copy mapped, both the source email (a. -> b., 9 Dec 2026: 720)."""
    import domain_guard
    monkeypatch.setattr(domain_guard, "require_not_source", lambda *a: None)
    raw = b"Message-ID: <spam@seed.test>\r\nSubject: Re: Renewal\r\n\r\nbody\r\n"
    gm, db, trashed, enc = _copies_gm(tmp_path, {"t2": (raw, ["SPAM"]), "t1": (raw, ["SPAM"])})
    kept = split_mail.keep_one_of_identical(gm, db, "u@a.test", "s1", enc(raw), [{"id": "t2"}, {"id": "t1"}])
    assert kept == [{"id": "t1"}] and trashed == ["t2"]
    note = db.conn.execute("SELECT error_message FROM audit_log WHERE item_type='dms_duplicate'").fetchone()[0]
    assert re.search(r"trashed ([\w-]+)", note).group(1) == "t2", "the verifier reads the trashed id from this note"


def test_copies_that_are_not_all_the_source_email_stay_for_a_person(tmp_path):
    import pytest
    raw = b"Message-ID: <spam@seed.test>\r\n\r\nbody\r\n"
    gm, db, trashed, enc = _copies_gm(tmp_path, {"t1": (raw, ["SPAM"]),
                                                 "t2": (b"Message-ID: <spam@seed.test>\r\n\r\nedited\r\n", ["SPAM"])})
    with pytest.raises(RuntimeError, match="absent or ambiguous"):
        split_mail.keep_one_of_identical(gm, db, "u@a.test", "s1", enc(raw), [{"id": "t1"}, {"id": "t2"}])
    assert trashed == []
