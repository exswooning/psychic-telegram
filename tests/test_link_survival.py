"""
tests/test_link_survival.py
===========================
The two halves of "the link still works after the source tenant is deleted".

A Drive URL names a file by id and nothing else, and files.copy mints a new
id, so a migrated email's links point at files that are about to be deleted.
link_rewrite fixes the copies we own; external_shares reports the ones we
never can. The expiry test is here rather than with the other ACL tests
because it is the same class of bug -- access that silently changes shape in
the move -- and it changes it in the dangerous direction.
"""

from __future__ import annotations

import base64
import email

import pytest

from db import MigrationDB
from link_rewrite import rewrite_raw
import external_shares

SRC = "1" + "A" * 32
TGT = "9" + "Z" * 32


def wrap(body: bytes, cte: str = "7bit", ctype: str = "text/plain") -> str:
    raw = (b"From: a@old.test\r\nTo: b@old.test\r\nMessage-ID: <keep@me>\r\n"
           b"Subject: s\r\nMIME-Version: 1.0\r\n"
           + f"Content-Type: {ctype}; charset=utf-8\r\n".encode()
           + f"Content-Transfer-Encoding: {cte}\r\n\r\n".encode() + body)
    return base64.urlsafe_b64encode(raw).decode()


def body_of(raw: str) -> bytes:
    msg = email.message_from_bytes(base64.urlsafe_b64decode(raw + "==="))
    return next(p for p in msg.walk() if not p.is_multipart()).get_payload(decode=True)


class TestRewritingMailWeOwn:
    def test_a_link_is_repointed_at_the_copy(self):
        raw, n = rewrite_raw(
            wrap(f"see https://docs.google.com/document/d/{SRC}/edit".encode()),
            {SRC: TGT}.get)
        assert n == 1
        assert TGT.encode() in body_of(raw)
        assert SRC.encode() not in body_of(raw)

    def test_a_message_with_nothing_to_rewrite_is_returned_untouched(self):
        """Most mail has no Drive link. It must not pay a re-encode, and more
        importantly must not risk one: re-serialising a message we had no
        reason to change is pure downside."""
        original = wrap(b"no links here at all")
        raw, n = rewrite_raw(original, {SRC: TGT}.get)
        assert n == 0
        assert raw is original

    def test_an_unknown_id_is_left_alone_not_mangled(self):
        """Links to files outside the migration -- another tenant, a drive we
        skipped -- have to survive as they are. A half-rewritten URL is worse
        than a dead one, because it looks live."""
        other = "7" + "Q" * 32
        raw, n = rewrite_raw(
            wrap(f"https://docs.google.com/document/d/{other}/edit".encode()),
            {SRC: TGT}.get)
        assert n == 0 and other.encode() in body_of(raw)

    @pytest.mark.parametrize("cte,body", [
        # The two cases a regex over the raw MIME cannot see. Quoted-printable
        # splits a long URL across a soft break, frequently mid-id...
        ("quoted-printable",
         b"https://docs.google.com/document/d/1AAAAAAAAAAAAAAA=\r\nAAAAAAAAAAAAAAAAA/edit"),
        # ...and a base64 part contains no readable URL whatsoever.
        ("base64",
         base64.encodebytes(f"https://docs.google.com/d/{SRC}/edit".encode())),
    ])
    def test_encoded_bodies_are_decoded_before_matching(self, cte, body):
        raw, n = rewrite_raw(wrap(body, cte), {SRC: TGT}.get)
        assert n == 1, f"{cte} body was not decoded before matching"
        assert TGT.encode() in body_of(raw)

    def test_the_message_id_survives(self):
        """The insert path keys its duplicate check on the RFC822 Message-ID.
        A rewrite that changed it would turn a resumed run into a mailbox
        full of doubles."""
        raw, _ = rewrite_raw(
            wrap(f"https://docs.google.com/document/d/{SRC}/edit".encode()),
            {SRC: TGT}.get)
        msg = email.message_from_bytes(base64.urlsafe_b64decode(raw + "==="))
        assert msg["Message-ID"] == "<keep@me>"

    def test_a_corrupt_message_is_passed_through_rather_than_lost(self):
        raw, n = rewrite_raw("!!!not base64!!!", {SRC: TGT}.get)
        assert n == 0 and raw == "!!!not base64!!!"


class TestReportingWhatWeCannotRewrite:
    @pytest.fixture
    def ledger(self, tmp_path):
        db = MigrationDB(str(tmp_path / "m.db"))
        db.init_schema()
        db.record_mapping("u@old.test", SRC, TGT, "file", source_name="Budget")
        for grantee in ("ext@partner.test", "colleague@old.test",
                        "moved@new.test", "anyone"):
            db.log_audit("u@old.test", f"{SRC}:{grantee}", "acl", "SUCCESS")
        return db

    @pytest.fixture
    def settings(self):
        class S:
            source_domain = "old.test"
            target_domain = "new.test"
        return S()

    def test_only_genuinely_external_people_are_listed(self, ledger, settings):
        """Both tenants' own domains are ours. Listing a colleague as an
        external collaborator would bury the handful of people who actually
        need emailing."""
        report = external_shares.collect(ledger, settings)
        assert [c["email"] for c in report["collaborators"]] == ["ext@partner.test"]

    def test_the_reported_url_points_at_the_target_copy(self, ledger, settings):
        report = external_shares.collect(ledger, settings)
        files = report["collaborators"][0]["files"]
        assert files == [{"name": "Budget",
                          "url": f"https://drive.google.com/open?id={TGT}"}]

    def test_public_links_are_counted_separately(self, ledger, settings):
        """An 'anyone with the link' grant has no one to notify, but the link
        still breaks -- so it is reported, not silently dropped."""
        assert external_shares.collect(ledger, settings)["public_link_grants"] == 1

    def test_a_grant_on_an_unmapped_file_is_flagged_not_guessed(self, ledger, settings):
        ledger.log_audit("u@old.test", "GHOSTID:ext@partner.test", "acl", "SUCCESS")
        report = external_shares.collect(ledger, settings)
        assert report["collaborators"][0]["unresolved"] == 1

    def test_external_shared_drive_members_are_included(self, ledger, settings):
        ledger.log_audit("admin@old.test", "ext@partner.test",
                         "shared_drive_member", "SUCCESS", "organizer on Finance")
        report = external_shares.collect(ledger, settings)
        assert report["collaborators"][0]["shared_drives"] == ["organizer on Finance"]


# ----------------------------------------------------------------------
# A timed share has to stay timed.
#
# expirationTime was simply not read from the source permission, so every
# share someone had deliberately time-boxed -- "the auditors get this until
# the 30th" -- was recreated on the target with no expiry at all. Nothing
# failed, nothing was logged, and the migration quietly granted more access
# than the source ever had. That is the one direction an access bug must
# never fail in.
# ----------------------------------------------------------------------
class TestATimedShareStaysTimed:
    @staticmethod
    def _grant(migrator, auth, perm):
        src, tgt = auth.source_drive("x"), auth.target_drive("y")
        src.perms["src-file"] = [dict(perm, id="p1")]
        migrator.src, migrator.tgt = src, tgt
        migrator._sync_acls("src-file", "tgt-file")
        return tgt.perms["tgt-file"]

    def test_a_future_expiry_is_carried_onto_the_new_grant(self, migrator, auth):
        from datetime import datetime, timedelta, timezone
        soon = (datetime.now(timezone.utc) + timedelta(days=30)
                ).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        created = self._grant(migrator, auth, {
            "type": "user", "role": "reader",
            "emailAddress": "auditor@partner.test", "expirationTime": soon})
        assert created and created[0].get("expirationTime") == soon

    def test_an_unexpiring_grant_gains_no_expiry(self, migrator, auth):
        created = self._grant(migrator, auth, {
            "type": "user", "role": "writer", "emailAddress": "ext@partner.test"})
        assert created and "expirationTime" not in created[0]

    def test_an_expiry_outside_drives_window_is_dropped_not_sent(self, migrator, auth):
        """Drive rejects an expiry more than a year out, and rejecting it fails
        the whole permissions.create. Losing the time box is bad; losing the
        grant entirely is worse."""
        created = self._grant(migrator, auth, {
            "type": "user", "role": "reader", "emailAddress": "ext@partner.test",
            "expirationTime": "2099-01-01T00:00:00.000Z"})
        assert created, "the grant itself must still be created"
        assert "expirationTime" not in created[0]

    def test_a_domain_grant_carries_none(self, migrator, auth):
        """Drive only accepts an expiry on user and group grants; sending one
        on a domain grant is a 400."""
        created = self._grant(migrator, auth, {
            "type": "domain", "role": "reader", "domain": "partner.test",
            "expirationTime": "2030-01-01T00:00:00.000Z"})
        assert created and "expirationTime" not in created[0]


# ----------------------------------------------------------------------
# Mail must not migrate ahead of Drive while link rewriting is on.
#
# Not a tidiness rule. Rewriting resolves ids through id_mapping, so with no
# Drive rows every link silently stays pointed at the source -- and the run
# reports full success. Re-running does not repair it either: the dedup skips
# a message already inserted, so those links are wrong permanently. The flag
# has to fail loudly or it is worse than being off.
# ----------------------------------------------------------------------
class TestMailWillNotRunAheadOfDrive:
    def test_it_refuses_before_inserting_anything(self, gmail_migrator, settings):
        """Beside Google's import, where an email with a link to a file that has no copy is held. Where Bitport migrates all
        the mail itself it goes, and its link follows once the file is there (lesson 320, test_relink_pending_mail)."""
        settings.rewrite_drive_links = settings.mail_only_with_links = True
        with pytest.raises(RuntimeError, match="no Drive files have migrated"):
            gmail_migrator.run()

    def test_it_runs_once_drive_has_migrated(self, gmail_migrator, settings, db):
        settings.rewrite_drive_links = True
        db.record_mapping("alice@tenanta.com", "f1", "t1", "file")
        gmail_migrator.run()          # must not raise

    def test_the_guard_is_off_when_the_feature_is(self, gmail_migrator, settings):
        """An empty ledger is the normal state for a mail-only migration. The
        guard must not break every run that never asked for rewriting."""
        settings.rewrite_drive_links = False
        gmail_migrator.run()


class TestBothFindingsAreActionableNotJustCounted:
    @pytest.fixture
    def ledger(self, tmp_path):
        db = MigrationDB(str(tmp_path / "m.db"))
        db.init_schema()
        db.record_mapping("u@old.test", SRC, TGT, "file", source_name="Budget")
        db.log_audit("u@old.test", f"{SRC}:anyone", "acl", "SUCCESS")
        db.log_audit("u@old.test", f"{SRC}:ext@partner.test", "acl", "SUCCESS")
        # granted, but nothing says where the file went
        db.log_audit("u@old.test", "ORPHAN1:ext@partner.test", "acl", "SUCCESS")
        return db

    @pytest.fixture
    def settings(self):
        class S:
            source_domain = "old.test"
            target_domain = "new.test"
        return S()

    def test_public_links_are_named_with_their_new_url(self, ledger, settings):
        """A public link has nobody to notify, so the only remedy is knowing
        which file it was and where it went."""
        r = external_shares.collect(ledger, settings)
        assert r["public_links"] == [
            {"name": "Budget", "url": f"https://drive.google.com/open?id={TGT}"}]

    def test_unmapped_grants_name_the_file_not_just_a_count(self, ledger, settings):
        c = external_shares.collect(ledger, settings)["collaborators"][0]
        assert c["unresolved"] == 1
        assert c["unresolved_source_ids"] == ["ORPHAN1"]

    def test_the_rendered_report_says_what_to_do_about_them(self, ledger, settings):
        text = external_shares.render(external_shares.collect(ledger, settings))
        assert "ORPHAN1" in text
        assert "no address to notify" in text


# ----------------------------------------------------------------------
# audit_log outlives id_mapping, on purpose.
#
# wipe_target and clear_user_mappings drop the mappings and deliberately keep
# the history -- "a tool that erases its own history cannot explain afterwards
# what it did". So a grant with no mapping is two different things, and this
# report called both a problem: on the live tenant it told the operator that
# 323 grants "need a re-run" when every one of them described a run whose
# target had since been wiped. That is the failure this codebase treats as
# worse than no number at all, because it sends someone to repair something
# that already worked. db.mapping_bounds documents the identical trap biting
# ledger_verify.
# ----------------------------------------------------------------------
class TestWipedHistoryIsNotOutstandingWork:
    @pytest.fixture
    def settings(self):
        class S:
            source_domain = "old.test"
            target_domain = "new.test"
        return S()

    @pytest.fixture
    def ledger(self, tmp_path):
        db = MigrationDB(str(tmp_path / "m.db"))
        db.init_schema()
        return db

    def _grant(self, db, item, ts):
        db.conn.execute(
            "INSERT INTO audit_log (source_user, item_id, item_type, status, "
            "timestamp) VALUES (?,?,?,?,?)",
            ("u@old.test", item, "acl", "SUCCESS", ts))
        db.conn.commit()

    def _mapping_at(self, db, src, tgt, ts):
        db.conn.execute(
            "INSERT INTO id_mapping (source_user, source_id, target_id, type, "
            "source_name, created_at) VALUES (?,?,?,?,?,?)",
            ("u@old.test", src, tgt, "file", "F", ts))
        db.conn.commit()

    def test_a_grant_older_than_the_mappings_is_history_not_a_gap(self, ledger, settings):
        self._mapping_at(ledger, SRC, TGT, "2026-03-01T00:00:00Z")
        self._grant(ledger, "GONE:ext@partner.test", "2026-01-01T00:00:00Z")
        c = external_shares.collect(ledger, settings)["collaborators"][0]
        assert c["superseded"] == 1
        assert c["unresolved"] == 0, "a wiped run must not read as outstanding work"

    def test_a_grant_contemporary_with_the_mappings_is_a_real_gap(self, ledger, settings):
        self._mapping_at(ledger, SRC, TGT, "2026-03-01T00:00:00Z")
        self._grant(ledger, "GONE:ext@partner.test", "2026-03-02T00:00:00Z")
        c = external_shares.collect(ledger, settings)["collaborators"][0]
        assert c["unresolved"] == 1 and c["superseded"] == 0
        assert c["unresolved_source_ids"] == ["GONE"]

    def test_a_user_whose_mappings_are_all_gone_reads_as_history(self, ledger, settings):
        """The whole-tenant wipe: audit rows survive, not one mapping does."""
        self._grant(ledger, "GONE:ext@partner.test", "2026-01-01T00:00:00Z")
        c = external_shares.collect(ledger, settings)["collaborators"][0]
        assert c["superseded"] == 1 and c["unresolved"] == 0

    def test_the_report_does_not_tell_them_to_re_run_wiped_history(self, ledger, settings):
        self._grant(ledger, "GONE:ext@partner.test", "2026-01-01T00:00:00Z")
        text = external_shares.render(external_shares.collect(ledger, settings))
        assert "nothing to chase" in text
        assert "re-run before the source is deleted" not in text


# ----------------------------------------------------------------------
# Telling the external collaborator, once.
#
# Grants are created with sendNotificationEmail=False on purpose: a
# collaborator on 336 files would otherwise get 336 emails. The consequence
# is that nobody ever tells them anything -- they hold valid access to URLs
# they have never seen while the URLs they do have die with the source. This
# is the missing message, and it mails people OUTSIDE both tenants, so the
# tests that matter are the ones about not sending it by accident.
# ----------------------------------------------------------------------
class TestNotifyingExternalCollaborators:
    @pytest.fixture
    def settings(self):
        class S:
            source_domain = "old.test"
            target_domain = "new.test"
            target_admin = "admin@new.test"
        return S()

    @pytest.fixture
    def collab(self):
        return {"email": "ext@partner.test", "file_count": 2,
                "files": [{"name": "Budget", "url": "https://drive.google.com/open?id=T1"},
                          {"name": "Plan", "url": "https://drive.google.com/open?id=T2"}],
                "shared_drives": ["fileOrganizer on Finance"],
                "unresolved": 0, "unresolved_source_ids": [], "superseded": 0}

    def test_the_message_carries_every_new_url(self, collab, settings):
        _, body = external_shares.compose(collab, settings)
        assert "https://drive.google.com/open?id=T1" in body
        assert "https://drive.google.com/open?id=T2" in body

    def test_it_says_where_a_shared_drive_actually_appears(self, collab, settings):
        """The specific confusion this exists to prevent: a shared drive shows
        under 'Shared drives', never under 'Shared with me', so a recipient
        looking in the obvious place finds nothing and assumes it is lost."""
        _, body = external_shares.compose(collab, settings)
        assert "Shared drives" in body and "Shared with me" in body

    def test_a_dry_run_sends_nothing_and_needs_no_credentials(self, collab, settings, capsys):
        """It must be safe to look at the messages before mailing anyone --
        including on a host with no target credentials at all."""
        report = {"collaborators": [collab]}
        assert external_shares.notify(report, settings, send=False) == 0
        assert "would send to ext@partner.test" in capsys.readouterr().out

    def test_nobody_with_nothing_to_say_is_mailed(self, settings, capsys):
        empty = {"email": "x@partner.test", "file_count": 0, "files": [],
                 "shared_drives": [], "unresolved": 3,
                 "unresolved_source_ids": [], "superseded": 0}
        external_shares.notify({"collaborators": [empty]}, settings, send=False)
        assert "anything to be told about" in capsys.readouterr().out

    def test_sending_requires_an_explicit_environment_confirmation(self, monkeypatch):
        """--send alone is not enough. This reaches people outside both
        tenants, and an accidental run cannot be recalled."""
        monkeypatch.delenv("EXTERNAL_NOTIFY_CONFIRM", raising=False)
        src = open("external_shares.py", encoding="utf-8").read()
        assert 'if args.send and not os.getenv("EXTERNAL_NOTIFY_CONFIRM")' in src
        assert "REFUSING to send" in src

    def test_send_is_never_the_default(self):
        src = open("external_shares.py", encoding="utf-8").read()
        seg = src.split('"--send"', 1)[1][:200]
        assert 'action="store_true"' in seg


# ----------------------------------------------------------------------
# A rewrite that nobody can see is indistinguishable from one that did not
# happen. links_rewritten was an in-memory counter that reached no payload
# and no page, and the rewrite is invisible by design -- the mail looks the
# same either way -- so confirming 17 repaired links on the live tenant
# meant querying the target Gmail API by hand.
# ----------------------------------------------------------------------
class TestARewriteLeavesEvidence:
    LINKED = (b"From: a@tenanta.com\r\nTo: b@tenanta.com\r\n"
              b"Subject: doc\r\nMIME-Version: 1.0\r\n"
              b"Content-Type: text/plain; charset=UTF-8\r\n\r\n"
              b"see https://docs.google.com/document/d/" + SRC.encode() + b"/edit\r\n")
    PLAIN = (b"From: a@tenanta.com\r\nTo: b@tenanta.com\r\n"
             b"Subject: none\r\nMIME-Version: 1.0\r\n"
             b"Content-Type: text/plain; charset=UTF-8\r\n\r\nno links here\r\n")

    @pytest.fixture
    def wired(self, gmail_migrator, auth, settings, db):
        settings.rewrite_drive_links = True
        db.record_mapping("alice@tenanta.com", SRC, TGT, "file")
        src = auth.source_gmail("alice@tenanta.com")
        gmail_migrator.src = src
        gmail_migrator.tgt = auth.target_gmail("alice@tenantb.com")
        return gmail_migrator, src, db

    @staticmethod
    def _rows(db):
        return db.conn.execute(
            "SELECT item_id, status, error_message FROM audit_log "
            "WHERE item_type='link_rewrite'").fetchall()

    def test_a_rewritten_message_writes_a_ledger_row(self, wired):
        mig, src, db = wired
        mid = src.add_message(self.LINKED, ["INBOX"])
        mig._migrate_one_message({"id": mid})
        assert self._rows(db), "the rewrite left no trace in the ledger"

    def test_the_row_says_how_many_links_moved(self, wired):
        mig, src, db = wired
        mid = src.add_message(self.LINKED, ["INBOX"])
        mig._migrate_one_message({"id": mid})
        assert "link(s) repointed" in (self._rows(db)[0]["error_message"] or "")

    def test_a_message_with_no_links_writes_nothing(self, wired):
        """Otherwise every message gains a row and the count means nothing."""
        mig, src, db = wired
        mid = src.add_message(self.PLAIN, ["INBOX"])
        mig._migrate_one_message({"id": mid})
        assert self._rows(db) == []

    def test_nothing_is_recorded_when_the_feature_is_off(
            self, gmail_migrator, auth, settings, db):
        settings.rewrite_drive_links = False
        db.record_mapping("alice@tenanta.com", SRC, TGT, "file")
        src = auth.source_gmail("alice@tenanta.com")
        gmail_migrator.src = src
        gmail_migrator.tgt = auth.target_gmail("alice@tenantb.com")
        mid = src.add_message(self.LINKED, ["INBOX"])
        gmail_migrator._migrate_one_message({"id": mid})
        assert self._rows(db) == []


class TestTheDetectorDoesNotInventLinks:
    """The pattern matched a bare "/d/", and base64's alphabet contains "/".

    A 2.8 MB attachment therefore produced "/d/" followed by twenty-plus
    base64 characters as a matter of course, and the detector read that as a
    Drive id. Measured on a real mailbox: 13 of 21 "link-bearing" messages
    had no link at all, every one of them an attachment blob.

    That inflated every link count taken, and in split mode would have routed
    precisely the heaviest messages through the engine -- the opposite of a
    mode whose whole purpose is to insert as little as possible.
    """

    BASE64_NOISE = (b"9gKgrdLX5vUTEAotYbl444kktmGCFk3A29tNk095V4NKd/d/"
                    b"z5IaFHB1KwLG3nwTSleqoiZT6hE2ITotbo3gGwNxMWaOivgx")

    def test_base64_noise_is_not_a_drive_link(self):
        from link_rewrite import DRIVE_ID
        assert DRIVE_ID.findall(self.BASE64_NOISE) == []

    def test_a_bare_folders_path_is_not_one_either(self):
        from link_rewrite import DRIVE_ID
        assert DRIVE_ID.findall(b"blob /folders/" + b"A" * 30) == []

    @pytest.mark.parametrize("url", [
        b"https://docs.google.com/document/d/1AAAAAAAAAAAAAAAAAAAAAAA/edit",
        b"https://docs.google.com/d/1BBBBBBBBBBBBBBBBBBBBBBB/edit",
        b"https://drive.google.com/open?id=1CCCCCCCCCCCCCCCCCCCCCCC",
        b"https://drive.google.com/drive/folders/1DDDDDDDDDDDDDDDDDDDDDDD",
        b"https://drive.google.com/file/d/1EEEEEEEEEEEEEEEEEEEEEEE/view",
    ])
    def test_every_real_shape_still_matches(self, url):
        from link_rewrite import DRIVE_ID
        assert len(DRIVE_ID.findall(url)) == 1

    def test_an_attachment_heavy_message_is_left_to_dms(self):
        """Split mode's whole economy depends on this: the big messages are
        the expensive inserts, and they are exactly what the false positive
        would have claimed."""
        from link_rewrite import rewrite_raw
        raw = (b"From: a@x.test\r\nSubject: s\r\nMIME-Version: 1.0\r\n"
               b"Content-Type: multipart/mixed; boundary=b\r\n\r\n"
               b"--b\r\nContent-Type: text/plain\r\n\r\nno links here\r\n"
               b"--b\r\nContent-Type: application/octet-stream\r\n"
               b"Content-Transfer-Encoding: base64\r\n\r\n"
               + self.BASE64_NOISE + b"\r\n--b--\r\n")
        assert rewrite_raw(base64.urlsafe_b64encode(raw).decode(), lambda fid: "T" * 33)[1] == 0

    def test_a_quoted_printable_html_link_is_still_caught(self):
        """The raw bytes cannot be scanned for this: a 76-column fold lands
        between the host and the id, so nothing that forbids whitespace can
        span it. rewrite_raw decodes each part first."""
        from link_rewrite import rewrite_raw, DRIVE_ID
        raw = (b"From: a@x.test\r\nSubject: s\r\nMIME-Version: 1.0\r\n"
               b"Content-Type: text/html; charset=UTF-8\r\n"
               b"Content-Transfer-Encoding: quoted-printable\r\n\r\n"
               b"<a href=3D\"https://drive.google.com/uc=\r\n"
               b"?export=3Dview&amp;id=3D1FFFFFFFFFFFFFFFFFFFFFFF\">x</a>\r\n")
        assert DRIVE_ID.search(raw) is None, "raw scan cannot span the fold"
        assert rewrite_raw(base64.urlsafe_b64encode(raw).decode(), lambda fid: "T" * 33)[1] == 1


class TestSeededLinkMailIsNotSelfDuplicating:
    """The two link-bearing messages the seeder plants had a Message-ID of
    drivelink-{0,1}-{localpart} -- fixed per user. Re-seeding a tenant then
    produced messages that were duplicates by Message-ID, which is what the
    engine's duplicate guard and DMS both dedupe on. Ten live copies of one
    message accumulated on a real target, each with its own ledger row.
    """

    def test_the_message_id_varies_with_the_file(self):
        import pathlib
        src = pathlib.Path("data-generator/seed_sandbox.py").read_text()
        assert 'msg_id=f"drivelink-{i}-{linkable[0]}"' in src
        assert "drivelink-{i}-{user.split" not in src


def test_seeded_message_ids_are_unique_per_message():
    """hash(subject + sender) over small subject and sender pools collided
    constantly, so distinct messages shipped with the same Message-ID --
    which is what the engine's duplicate guard and DMS both dedupe on. On a
    real target that read as 72 duplicated messages for one user, worst case
    7 copies, all of them different mail wearing the same name."""
    import pathlib
    src = pathlib.Path("data-generator/seed_sandbox.py").read_text()
    assert "uuid.uuid4().hex}@seed.test" in src
    assert "abs(hash(subject + sender))" not in src
