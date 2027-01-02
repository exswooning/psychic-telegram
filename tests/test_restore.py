"""Restore from a backup (restore.py, phase 1 of docs/tasks/backup-restore.md): mbox (Takeout, Thunderbird, Apple),
EML, EMLX, Maildir and cPanel backups, alone, in a folder or inside a zip or tar.gz, into Gmail with the message's own
date, its folders as labels, nothing twice and nothing dropped silently. Small synthetic samples, made here."""
import io
import json
import os
import plistlib
import tarfile
import zipfile

import pytest

import restore as R
from db import bulk_seed_identities
from tests.conftest import TGT_USER


@pytest.fixture(autouse=True)
def _reports(tmp_path, monkeypatch):
    monkeypatch.setattr(R, "HERE", str(tmp_path / "box"))


def msg(subject, mid=None, body="hello\n", extra=""):
    head = (f"From: a@x.example\nTo: {TGT_USER}\nSubject: {subject}\nDate: Mon, 1 Jan 2024 10:00:00 +0000\n"
            + (f"Message-ID: <{mid}>\n" if mid else "") + extra)
    return (head + "\n" + body).encode()


def _write(path, data: bytes):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)


def _items(path):
    return list(R.read_backup(str(path)))


def test_an_mbox_with_takeout_labels_and_quoting_undone(tmp_path):
    mbox = (b"From MAILER-DAEMON Mon Jan  1 10:00:00 2024\n"
            + msg("one", "m1@x", body=">From the start of a line\n>>From a quoted one\n",
                  extra="X-Gmail-Labels: Inbox,Starred,Clients/Acme\n")
            + b"\nFrom MAILER-DAEMON Mon Jan  1 11:00:00 2024\n"
            + msg("two", "m2@x", extra="X-Gmail-Labels: Sent,Unread,Spam\n") + b"\n")
    _write(tmp_path / "Takeout.mbox", mbox)
    one, two = _items(tmp_path / "Takeout.mbox")
    assert b"\nFrom the start of a line\n>From a quoted one\n" in one.raw and not one.raw.endswith(b"\n\n")
    assert R.placement(one) == ({"INBOX", "STARRED"}, ["Clients/Acme"], False)
    assert R.placement(two) == ({"SENT", "UNREAD"}, [R.JUNK_LABEL], False)          # Spam: never Gmail's SPAM


def test_thunderbird_and_apple_status_headers_give_read_and_starred():
    tb = R._mbox_item([msg("t", "t@x", extra="X-Mozilla-Status: 0005\n")], "Inbox", "x")
    apple = R._mbox_item([msg("a", "a@x", extra="Status: O\nX-Status: F\n")], "Inbox", "x")
    assert tb.flags == {"read", "starred"} and apple.flags == {"starred"}            # Status O: seen, not read


def test_eml_and_emlx_files_in_folders(tmp_path):
    raw = msg("apple", "e1@x")
    _write(tmp_path / "Clients" / "2024" / "a.eml", msg("eml", "e0@x"))
    _write(tmp_path / "Inbox.mbox" / "X" / "Data" / "Messages" / "1.emlx",
           f"{len(raw)}\n".encode() + raw + plistlib.dumps({"flags": 17}))      # read + flagged
    by = {i.folder: i for i in _items(tmp_path)}
    assert set(by) == {"Clients/2024", "Inbox"}
    assert by["Inbox"].raw == raw and by["Inbox"].flags == {"read", "starred"}


def _maildir(root):
    _write(root / "cur" / "1:2,S", msg("read", "d1@x"))
    _write(root / "new" / "2", msg("new", "d2@x"))
    _write(root / "cur" / "3:2,FS", msg("starred", "d3@x"))
    _write(root / ".Sent" / "cur" / "4:2,S", msg("sent", "d4@x"))
    _write(root / ".Work.Clients" / "cur" / "5:2,S", msg("work", "d5@x"))
    _write(root / ".&AOk-t&AOk-" / "cur" / "6:2,S", msg("summer", "d6@x"))
    _write(root / ".Junk" / "cur" / "7:2,S", msg("junk", "d7@x"))
    _write(root / ".Drafts" / "cur" / "8:2,DS", msg("draft", "d8@x"))
    _write(root / "dovecot-uidlist", b"3 V1 N9\n")                                  # an index, not mail


def test_a_maildir_with_its_flags_and_folders(tmp_path):
    _maildir(tmp_path / "md")
    got = {(i.folder, i.raw.split(b"Subject: ")[1].split(b"\n")[0].decode()): i for i in _items(tmp_path / "md")}
    assert set(got) == {("Inbox", "read"), ("Inbox", "new"), ("Inbox", "starred"), ("Sent", "sent"),
                        ("Work/Clients", "work"), ("été", "summer"), ("Junk", "junk"), ("Drafts", "draft")}
    assert got[("Inbox", "new")].flags == frozenset() and got[("Inbox", "starred")].flags == {"read", "starred"}
    assert R.placement(got[("Drafts", "draft")])[2] and R.placement(got[("Inbox", "new")])[0] == {"INBOX", "UNREAD"}


def _cpanel(path):
    with tarfile.open(path, "w:gz") as t:
        for name, data in (("cpmove-acme/homedir/mail/acme.com/info/cur/1:2,S", msg("info inbox", "c1@x")),
                           ("cpmove-acme/homedir/mail/acme.com/info/.Junk/cur/2:2,S", msg("info junk", "c2@x")),
                           ("cpmove-acme/homedir/mail/acme.com/sales/new/3", msg("sales new", "c3@x")),
                           ("cpmove-acme/homedir/mail/cur/4:2,S", msg("own", "c4@x")),
                           ("cpmove-acme/homedir/public_html/index.html", b"<html></html>")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))


def test_a_cpanel_backup_reads_each_mailbox(tmp_path):
    _cpanel(tmp_path / "cpmove-acme.tar.gz")
    seen = {(i.mailbox, i.folder) for i in _items(tmp_path / "cpmove-acme.tar.gz")}
    assert seen == {("info@acme.com", "Inbox"), ("info@acme.com", "Junk"), ("sales@acme.com", "Inbox"),
                    (R.CPANEL_OWN, "Inbox")}


def test_a_takeout_zip_is_read_member_by_member(tmp_path):
    p = tmp_path / "takeout-001.zip"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("Takeout/Mail/All mail Including Spam and Trash.mbox",
                   b"From x Mon Jan  1 10:00:00 2024\n" + msg("z", "z@x", extra="X-Gmail-Labels: Archived,Opened\n"))
        z.writestr("Takeout/archive_browser.html", b"<html></html>")
    (item,) = _items(p)
    assert R.placement(item) == (set(), [], False)              # archived and read: no label at all


def test_a_folder_under_a_name_gmail_keeps_goes_under_restored():
    assert R.placement(R.Item(raw=b"x", folder="Inbox/Clients"))[1] == ["Restored/Inbox/Clients"]
    assert R.placement(R.Item(raw=b"x", folder="[Gmail]/Sent Mail"))[0] == {"SENT"}


def test_a_restore_into_gmail_labels_dates_drafts_and_names_what_it_could_not(tmp_path, auth, db, settings,
                                                                             monkeypatch):
    md = tmp_path / "md"
    _maildir(md)
    _write(md / ".Work.Clients" / "cur" / "9:2,S", msg("starred", "d3@x"))     # a second copy of d3, another folder
    _write(md / "cur" / "10:2,S", b"")                                              # broken: nothing in it
    _write(md / "cur" / "11:2,S", msg("huge", "big@x", body="x" * 400))
    monkeypatch.setattr(R, "MAX_BYTES", 300)
    rep = R.run(auth, db, settings, str(md), TGT_USER, apply=True)
    g = auth.target_gmail(TGT_USER)
    ids = {l["name"]: l["id"] for l in g.labels}
    by_subject = {R.describe(base64_raw(m))["subject"]: m["labelIds"] for m in g.messages.values()}
    assert by_subject["read"] == ["INBOX"] and set(by_subject["new"]) == {"INBOX", "UNREAD"}
    assert set(by_subject["starred"]) == {"INBOX", "STARRED", ids["Work/Clients"]}   # the second copy's label added
    assert by_subject["sent"] == ["SENT"] and by_subject["junk"] == [ids[R.JUNK_LABEL]]
    assert "SPAM" not in {l for v in by_subject.values() for l in v} and {"Work", "Work/Clients", "été"} <= set(ids)
    assert len(g.drafts) == 1 and "draft" not in by_subject
    assert {m["_internalDateSource"] for m in g.messages.values()} == {"dateHeader"}
    folders = rep["mailboxes"][TGT_USER]["folders"]
    total = lambda k: sum(f[k] for f in folders.values())      # noqa: E731 - which copy comes first is the walk's order
    assert (total("restored"), total("secondCopy"), folders["Inbox"]["tooBig"], folders["Inbox"]["broken"]) == (8, 1, 1, 1)
    assert sorted(p["why"].split(",")[0] for p in rep["problems"]) == ["0 MB", "no message headers"]
    assert {n: v.get("short") for n, v in rep["mailboxes"][TGT_USER]["labels"].items()} == {
        "INBOX": 0, "SENT": 0, "Work/Clients": 0, "été": 0, R.JUNK_LABEL: 0}
    assert oct(os.stat(rep["file"]).st_mode & 0o777) == "0o600" and json.load(open(rep["file"]))["applied"]
    inserted = len(g.messages)
    again = R.run(auth, db, settings, str(md), TGT_USER, apply=True)                # a rerun restores nothing twice
    again_f = again["mailboxes"][TGT_USER]["folders"]
    assert len(g.messages) == inserted and sum(f["alreadyThere"] for f in again_f.values()) == 8


def base64_raw(m):
    import base64
    return base64.urlsafe_b64decode(m["raw"])


def test_mail_the_mailbox_already_holds_is_not_inserted_again(tmp_path, auth, db, settings):
    import base64
    _write(tmp_path / "one.eml", msg("migrated already", "here@x"))
    g = auth.target_gmail(TGT_USER)
    g.messages["m0"] = {"id": "m0", "raw": base64.urlsafe_b64encode(msg("migrated already", "here@x")).decode(),
                        "labelIds": ["INBOX"]}
    rep = R.run(auth, db, settings, str(tmp_path / "one.eml"), TGT_USER, apply=True)
    assert len(g.messages) == 1 and rep["mailboxes"][TGT_USER]["folders"]["(top)"]["alreadyThere"] == 1


def test_a_cpanel_restore_follows_the_user_map_and_names_the_account_mailbox(tmp_path, auth, db, settings):
    _cpanel(tmp_path / "cp.tar.gz")
    bulk_seed_identities(db, [("info@acme.com", TGT_USER)])
    rep = R.run(auth, db, settings, str(tmp_path / "cp.tar.gz"), None, apply=True)
    assert set(rep["mailboxes"]) == {TGT_USER, "sales@tenantb.com"}                 # sales: its own name, the target
    assert len(auth.target_gmail("sales@tenantb.com").messages) == 1
    assert rep["notMail"] == {"other": 1, R.CPANEL_OWN: 1}


def test_a_plan_writes_nothing_and_a_target_off_the_migration_is_refused(tmp_path, auth, db, settings):
    _write(tmp_path / "one.eml", msg("plan", "p@x"))
    rep = R.run(auth, db, settings, str(tmp_path / "one.eml"), TGT_USER, apply=False)
    assert rep["mailboxes"][TGT_USER]["folders"]["(top)"]["restored"] == 1 and not rep["applied"]
    assert auth.target_gmail(TGT_USER).messages == {}
    assert not db.conn.execute("SELECT name FROM sqlite_master WHERE name='restore_items'").fetchone()
    with pytest.raises(SystemExit, match="not on this migration's target"):
        R.run(auth, db, settings, str(tmp_path / "one.eml"), "alice@elsewhere.example", apply=True)
    with pytest.raises(SystemExit, match="needs --to"):
        R.run(auth, db, settings, str(tmp_path / "one.eml"), None, apply=True)


def test_a_vcard_a_calendar_and_yaml_are_counted_not_mailed(tmp_path):
    """Lesson 159: "word:" opens each of them, and a Takeout's contact cards came back as emails."""
    d = tmp_path / "Takeout"
    d.mkdir()
    (d / "all.vcf").write_bytes(b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:A B\r\nEND:VCARD\r\n")
    (d / "me.ics").write_bytes(b"BEGIN:VCALENDAR\r\nX-WR-CALNAME:me\r\nEND:VCALENDAR\r\n")
    (d / "x.yaml").write_bytes(b"domain: a.com\nuser: b\n")
    (d / "m.eml").write_bytes(b"X-Odd: 1\r\nSubject: s\r\n\r\nhi")
    counts = {}
    assert [i.ref for i in R.read_backup(str(d), counts)] == ["m.eml"] and counts == {"other": 3}


def test_a_message_kept_as_a_hard_link_is_restored_in_both_folders(tmp_path):
    """Lesson 159: Dovecot keeps a message copied to a second folder as a hard link, and tar stores no bytes for it."""
    import os
    import tarfile
    for p in ("mail/cur", "mail/.Work/cur"):
        (tmp_path / p).mkdir(parents=True)
    (tmp_path / "mail/cur/1:2,S").write_bytes(b"Message-ID: <1@x>\n\nhi")
    os.link(tmp_path / "mail/cur/1:2,S", tmp_path / "mail/.Work/cur/1:2,S")
    with tarfile.open(tmp_path / "b.tar.gz", "w:gz") as t:
        t.add(tmp_path / "mail", arcname="mail")
    got = {i.folder: i.raw for i in R.read_backup(str(tmp_path / "b.tar.gz"))}
    assert set(got) == {"Inbox", "Work"} and len(set(got.values())) == 1
