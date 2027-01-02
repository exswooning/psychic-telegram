"""Mail written before a file it links had a copy keeps the source link; once the file is copied, the repair
repoints it (F-disk, a. -> b., 13 Dec 2026: 29 emails, files copied ten minutes after the mail)."""
import base64
import json

import gmail_engine as G
import repair
from tests.conftest import SRC_USER, TGT_USER

FID = "1Mz6fFY98CKOkz_3AEQA4ZeNUaRoNNeWDJWmtYmTgHCg"
TFID = "1AmcJdoh161fxZXuqC3-4pbEJnHRStNYr_lIvee7OgQ8"


def _bodies(box):
    return [base64.urlsafe_b64decode(m["raw"] + "=" * (-len(m["raw"]) % 4)) if isinstance(m.get("raw"), str) else m.get("raw", b"")
            for m in box.messages.values()]


def test_a_link_left_on_the_source_is_repointed_once_its_file_is_copied(auth, db, settings, identity, monkeypatch):
    import domain_guard
    monkeypatch.setattr(domain_guard, "source_domains", lambda: {settings.source_domain})
    settings.rewrite_drive_links = True
    settings.mail_only_with_links = False
    sid = auth.source_gmail(SRC_USER).add_message(
        b"Message-ID: <late@test>\r\nSubject: plan\r\nContent-Type: text/plain\r\n\r\n"
        b"https://docs.google.com/document/d/" + FID.encode() + b"/edit", ["INBOX"])
    db.record_mapping(SRC_USER, "other-file", "other-copy", "file")     # Drive has run; this one file was held back
    G.GmailMigrator(auth, db, settings, SRC_USER, TGT_USER).run()
    row = db.get_audit(SRC_USER, sid, "link_pending")
    assert row["status"] == "LINK_PENDING" and json.loads(row["error_message"]) == [FID]
    assert repair.relink_pending_mail(auth, db, settings, apply=True)["relinked"] == 0     # nothing copied yet

    db.record_mapping(SRC_USER, FID, TFID, "file")                                          # the repair copied the file
    got = repair.relink_pending_mail(auth, db, settings, apply=True)
    assert got["relinked"] == 1 and not got["errors"], got
    tgt = auth.target_gmail(TGT_USER)
    live = [b for m, b in zip(tgt.messages.values(), _bodies(tgt)) if "TRASH" not in (m.get("labelIds") or [])]
    assert len(live) == 1 and TFID.encode() in live[0] and FID.encode() not in live[0]
    assert db.get_audit(SRC_USER, sid, "link_pending")["status"] == "LINK_RESOLVED"
    assert repair.relink_pending_mail(auth, db, settings, apply=True)["pending"] == 0


def test_mail_follows_a_file_that_is_copied_again(auth, db, settings, identity, monkeypatch):
    """Lesson 73: a re-copy gives the file a new id; the mail already rewritten to the old copy follows it."""
    import domain_guard
    monkeypatch.setattr(domain_guard, "source_domains", lambda: {settings.source_domain})
    settings.rewrite_drive_links = True
    settings.mail_only_with_links = False
    db.record_mapping(SRC_USER, FID, TFID, "file")
    auth.source_gmail(SRC_USER).add_message(
        b"Message-ID: <recopy@test>\r\nSubject: plan\r\nContent-Type: text/plain\r\n\r\n"
        b"https://docs.google.com/document/d/" + FID.encode() + b"/edit", ["INBOX"])
    G.GmailMigrator(auth, db, settings, SRC_USER, TGT_USER).run()
    newer = "1NewCopyOfTheSameFile_abcdefghijklmnopqrstuvw"
    db.record_mapping(SRC_USER, FID, newer, "file")                       # a lossy copy was replaced
    got = repair.relink_pending_mail(auth, db, settings, apply=True)
    assert got["relinked"] == 1 and not got["errors"], got
    tgt = auth.target_gmail(TGT_USER)
    live = [b for m, b in zip(tgt.messages.values(), _bodies(tgt)) if "TRASH" not in (m.get("labelIds") or [])]
    assert len(live) == 1 and newer.encode() in live[0] and TFID.encode() not in live[0]


def test_an_email_the_old_mailbox_does_not_give_keeps_its_copy_and_waits(auth, db, settings, identity, monkeypatch):
    """Its copy was put in the Trash before the old email was read: a mailbox that did not answer left nothing (lesson 317)."""
    import domain_guard
    monkeypatch.setattr(domain_guard, "source_domains", lambda: {settings.source_domain})
    settings.rewrite_drive_links = True
    settings.mail_only_with_links = False
    box = auth.source_gmail(SRC_USER)
    sid = box.add_message(b"Message-ID: <late@test>\r\nSubject: plan\r\nContent-Type: text/plain\r\n\r\n"
                          b"https://docs.google.com/document/d/" + FID.encode() + b"/edit", ["INBOX"])
    db.record_mapping(SRC_USER, "other-file", "other-copy", "file")
    G.GmailMigrator(auth, db, settings, SRC_USER, TGT_USER).run()
    db.record_mapping(SRC_USER, FID, TFID, "file")
    live = lambda: [m for m in auth.target_gmail(TGT_USER).messages.values() if "TRASH" not in (m.get("labelIds") or [])]      # noqa: E731
    box.fail_next("messages.get", 503, "backendError", times=50)
    repair.relink_pending_mail(auth, db, settings, apply=True)
    assert len(live()) == 1 and db.get_audit(SRC_USER, sid, "link_pending")["status"] == "LINK_PENDING"
    box._faults.clear()
    assert repair.relink_pending_mail(auth, db, settings, apply=True)["relinked"] == 1 and len(live()) == 1
    assert db.get_audit(SRC_USER, sid, "link_pending")["status"] == "LINK_RESOLVED"
