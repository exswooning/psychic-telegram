"""What dharan's 438 unclassified Drive findings were (2026-10-24), each pinned.

- ~77 files personal accounts put into the users' OWN folders: never walked, never copied.
- ~118 of Bitport's own copies, owned by the target domain and still readable by the
  source user who made them: read by the verifier as unmapped source files.
- 105+ files the ledger skipped with a reason: read by the verifier as unmapped.
"""
import verify_sample as V
from tests.conftest import SRC_USER, TGT_USER
from tests.fakes import http_error


def _own_folder_with(src, owner):
    folder = src.add_folder("Shared with a ward clerk")
    fid = src.add_binary("receipt.pdf", parent=folder)
    src.store[fid]["owners"] = [{"emailAddress": owner}]
    return folder, fid


def test_an_outsiders_file_in_the_users_own_folder_is_copied_there(migrator, auth, db, settings):
    settings.migrate_external_shares = True
    src = auth.source_drive(SRC_USER)
    folder, fid = _own_folder_with(src, "ward15tax@gmail.com")
    migrator.run()
    tid = db.get_target_id(SRC_USER, fid, "file")
    assert tid, "nobody else's run can carry it"
    tgt = auth.target_drive(TGT_USER)
    assert tgt.store[tid]["parents"] == [db.get_target_id(SRC_USER, folder, "folder")]


def test_a_colleagues_or_the_targets_file_there_is_left_alone(migrator, auth, db, settings):
    settings.migrate_external_shares = True
    src = auth.source_drive(SRC_USER)
    _, colleague = _own_folder_with(src, "bob@tenanta.com")
    _, ours = _own_folder_with(src, "alice@tenantb.com")
    migrator.run()
    assert not db.get_target_id(SRC_USER, colleague, "file")     # the colleague's run carries it
    assert not db.get_target_id(SRC_USER, ours, "file")          # already Bitport's own copy


def test_the_verifier_does_not_count_the_targets_own_copies(auth, db, settings, identity):
    settings.migrate_external_shares = True
    src = auth.source_drive(SRC_USER)
    fid = src.add_binary("karyapalika baithak.jpg")
    src.store[fid]["owners"] = [{"emailAddress": "alice@tenantb.com"}]
    r = V.run(auth, db, settings, [SRC_USER], ("drive",), progress=lambda *_: None)
    d = r["users"][SRC_USER]["drive"]
    assert not d["notCopied"] and d["sourceInventory"]["unmapped"] == 0


def test_the_verifier_accounts_for_a_reasoned_skip(auth, db, settings, identity):
    src = auth.source_drive(SRC_USER)
    skipped = src.add_binary("in another org's drive.pdf")
    lost = src.add_binary("never copied.pdf")
    db.log_audit(SRC_USER, skipped, "file", "SKIPPED_OTHER_ORG_SHARED_DRIVE", "in another organisation's shared drive (drive 0AOther)")
    r = V.run(auth, db, settings, [SRC_USER], ("drive",), progress=lambda *_: None)
    d = r["users"][SRC_USER]["drive"]
    assert [i["id"] for i in d["notCopied"]] == [lost]
    assert d["sourceInventory"]["notCopiedByDecision"] == 1


def test_an_office_file_is_compared_by_its_bytes_not_the_docs_api(migrator, auth, db, settings, identity):
    """Live: 31 .docx/.pptx read 'must not be an Office file' -- Word's mimeType ends in
    '.document' and PowerPoint's in '.presentation', so they went to the Docs/Slides API."""
    src = auth.source_drive(SRC_USER)
    for name, mime in (("a.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
                       ("b.pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation")):
        src.add_binary(name, mime=mime)
    migrator.run()
    r = V.run(auth, db, settings, [SRC_USER], ("drive",), progress=lambda *_: None)
    d = r["users"][SRC_USER]["drive"]
    assert not d["errors"], d["errors"]
    assert r["verdict"] == "IDENTICAL"


def test_repair_re_walks_a_user_the_check_found_an_uncopied_file_for(db):
    import repair
    from db import bulk_seed_identities
    bulk_seed_identities(db, [(SRC_USER, TGT_USER)])
    db.conn.execute("CREATE TABLE IF NOT EXISTS verification_repair_queue (source_user TEXT, service TEXT, "
                    "state TEXT, detail TEXT)")
    db.conn.execute("INSERT INTO verification_repair_queue VALUES (?, 'drive', 'QUEUED', ?)",
                    (SRC_USER, '{"status": "UNMAPPED_SOURCE", "id": "x"}'))
    assert repair.unmapped_source_users(db) == [SRC_USER]
    db.conn.execute("UPDATE verification_repair_queue SET state='RESOLVED'")
    assert repair.unmapped_source_users(db) == []


def test_an_old_misread_shared_drive_skip_is_a_gap_not_a_decision():
    from migration_checks import accounted_for
    assert accounted_for("SKIPPED_OTHER_ORG_SHARED_DRIVE", "x\nin another organisation's shared drive (drive 0A1)")
    assert not accounted_for("SKIPPED_OTHER_ORG_SHARED_DRIVE", "x\nin another organisation's shared drive, shared with")
    assert accounted_for("SKIPPED_NO_DOWNLOAD", "")


def test_a_download_that_fails_leaves_no_file_behind(migrator, settings, tmp_path):
    """Live: failed downloads left 6.9 GB of partial files in scratch and filled the box."""
    import os
    settings.scratch_dir = str(tmp_path / "scratch")

    def broken():
        raise OSError(28, "No space left on device")
    try:
        migrator._download_via(broken)
    except OSError:
        pass
    assert os.listdir(settings.scratch_dir) == []


def test_a_large_file_is_streamed_never_staged_on_disk(migrator, auth, db, settings, tmp_path, monkeypatch):
    """Live: four 2.4-3.4 GB files downloading at once held 11 GB of the box's 38 GB disk."""
    import os
    import drive_engine
    monkeypatch.setattr(drive_engine, "STREAM_ABOVE_BYTES", 4)
    settings.scratch_dir = str(tmp_path / "scratch")
    staged = []
    real = drive_engine.DriveMigrator._scratch_path
    monkeypatch.setattr(drive_engine.DriveMigrator, "_scratch_path",
                        lambda self: staged.append(1) or real(self))
    src = auth.source_drive(SRC_USER)
    fid = src.add_binary("big.mp4", data=b"0123456789", mime="video/mp4")
    migrator.run()
    tid = db.get_target_id(SRC_USER, fid, "file")
    assert tid and auth.target_drive(TGT_USER).content[tid] == b"0123456789"
    assert staged == []                                   # nothing went through scratch
    assert "streamed" in db.get_audit(SRC_USER, fid, "file")["error_message"]


def _shared_in(src, name, owner, can_share, size=None):
    fid = src.add_binary(name)
    f = src.store[fid]
    f["owners"] = [{"emailAddress": owner}]
    f["parents"] = ["someone-elses-folder"]
    f["capabilities"] = {**(f.get("capabilities") or {}), "canShare": can_share, "canEdit": can_share}
    if size is not None:
        f["size"] = str(size)
    return fid


def test_access_mode_grants_what_it_can_and_copies_the_rest(migrator, auth, db, settings, monkeypatch):
    """Operator, 11 Dec 2026: outsiders' shares reach the new account by a grant; what cannot be granted is copied."""
    import auth as auth_mod
    monkeypatch.setattr(auth_mod, "_GRANT_DOMAINS", set())
    settings.migrate_external_shares, settings.external_shares_mode = True, "access"
    src = auth.source_drive(SRC_USER)
    granted = _shared_in(src, "editable.pdf", "client@gmail.com", can_share=True)
    viewed = _shared_in(src, "view-only.pdf", "client@gmail.com", can_share=False)
    migrator.run()
    rows = dict(db.conn.execute("SELECT item_id, status FROM audit_log WHERE item_type='outsider_access'").fetchall())
    assert rows == {granted: "GRANTED", viewed: "COPIED"}, rows
    assert not db.get_target_id(SRC_USER, granted, "file")       # not copied: the new account has access instead
    assert db.get_target_id(SRC_USER, viewed, "file")            # copied: the only way it reaches the target


def test_access_mode_links_what_the_new_account_can_already_open(migrator, auth, db, settings, monkeypatch):
    """designzgenius.com, 11 Dec 2026: a 223 GB folder the user may only view, shared by link, so the new account
    opens it: a shortcut in its My Drive, never a copy."""
    import auth as auth_mod
    monkeypatch.setattr(auth_mod, "_GRANT_DOMAINS", set())
    settings.migrate_external_shares, settings.external_shares_mode = True, "access"
    src, tgt = auth.source_drive(SRC_USER), auth.target_drive(TGT_USER)
    linked = _shared_in(src, "PICTURES.zip", "sonamgears@gmail.com", can_share=False)
    tgt.store[linked] = dict(src.store[linked])                     # opens for the new account by link
    migrator.run()
    rows = dict(db.conn.execute("SELECT item_id, status FROM audit_log WHERE item_type='outsider_access'").fetchall())
    assert rows == {linked: "LINK_ACCESS"}, rows
    assert not db.get_target_id(SRC_USER, linked, "file")
    shortcuts = [f for f in tgt.store.values() if (f.get("shortcutDetails") or {}).get("targetId") == linked]
    folders = [k for k, f in tgt.store.items() if f.get("name") == migrator.LINKS_FOLDER]
    assert len(folders) == 1 and tgt.store[folders[0]]["parents"] == [tgt.root_id]
    assert len(shortcuts) == 1 and shortcuts[0]["parents"] == folders     # in one folder, not loose in My Drive
    migrator._links_folder(tgt.root_id)                                     # found again, never a second one
    assert len([f for f in tgt.store.values() if f.get("name") == migrator.LINKS_FOLDER]) == 1


def test_bitports_own_staged_copies_are_not_an_outsiders_share(migrator, auth, db, settings, monkeypatch):
    """infinexcreation.com (26 Dec 2026): the outsider scan ran while the user's server-side copies sat in
    Bitport's own staging drive on the target, where the source user is an organizer. Three of them read as
    shares from another organisation's drive, FAILED their grants and opened incident 961 (lesson 114)."""
    import auth as auth_mod
    monkeypatch.setattr(auth_mod, "_GRANT_DOMAINS", set())
    settings.migrate_external_shares, settings.external_shares_mode = True, "access"
    src = auth.source_drive(SRC_USER)
    staged = _shared_in(src, "carls event.mp4", "nobody@example.org", can_share=True)
    theirs = _shared_in(src, "their plan.pdf", "nobody@example.org", can_share=True)
    for fid, drive in ((staged, "0AStaging"), (theirs, "0AOtherOrg")):
        src.store[fid]["owners"], src.store[fid]["driveId"] = [], drive
    migrator.src, migrator.tgt = src, auth.target_drive(TGT_USER)
    migrator._staging_drive_id = "0AStaging"
    migrator._external_access(migrator.tgt.root_id)
    rows = {r[0] for r in db.conn.execute("SELECT item_id FROM audit_log WHERE item_type='outsider_access'")}
    assert staged not in rows and theirs in rows, rows


def test_a_drive_google_says_nothing_about_is_left_for_the_next_run(migrator, auth, db, settings, monkeypatch):
    """Lesson 309: no answer read as "not Bitport's own", so copies on their way could be shared one by one once more."""
    import auth as auth_mod
    monkeypatch.setattr(auth_mod, "_GRANT_DOMAINS", set())
    settings.migrate_external_shares, settings.external_shares_mode = True, "access"
    src = auth.source_drive(SRC_USER)
    fid = _shared_in(src, "carls event.mp4", "nobody@example.org", can_share=True)
    src.store[fid]["owners"], src.store[fid]["driveId"] = [], "0AOtherOrg"
    migrator.src, migrator.tgt = src, auth.target_drive(TGT_USER)
    src.fail_next("drives.get", 503, "backendError", settings.max_retries + 1)
    said = lambda: dict(db.conn.execute("SELECT item_id, status FROM audit_log WHERE item_type='outsider_access'").fetchall())      # noqa: E731
    migrator._external_access(migrator.tgt.root_id)
    assert said() == {}
    migrator._external_access(migrator.tgt.root_id)
    assert list(said()) == [fid]


def test_nobodys_shared_drive_file_is_an_outsiders_while_the_drives_cannot_be_listed(migrator, auth, db, settings, monkeypatch):
    """The old Workspace's own drives were not known in such a run, and single files of them were shared again with the new
    account, or copied into its My Drive, beside the drive's own copy (lesson 306)."""
    import auth as auth_mod
    monkeypatch.setattr(auth_mod, "_GRANT_DOMAINS", set())
    settings.migrate_external_shares, settings.external_shares_mode, settings.max_retries = True, "access", 0
    src, admin = auth.source_drive(SRC_USER), auth.source_drive(settings.source_admin)
    for name, drive in (("budget.xlsx", "0ASales"), ("their plan.pdf", "0AOtherOrg")):
        fid = _shared_in(src, name, "nobody@example.org", can_share=True)
        src.store[fid]["owners"], src.store[fid]["driveId"] = [], drive
    admin.shared_drives["0ASales"] = {"id": "0ASales", "name": "Sales"}      # they are told of their own Workspace's alone
    migrator.src, migrator.tgt = src, auth.target_drive(TGT_USER)
    seen = lambda: [r[0].split('"name": "')[1].split('"')[0] for r in db.conn.execute(      # noqa: E731
        "SELECT error_message FROM audit_log WHERE item_type='outsider_access'")]
    admin.fail_next("drives.list", 500, "backendError", 1)
    migrator._external_access(migrator.tgt.root_id)
    assert seen() == []
    db.__dict__.pop("_our_drives")      # the next run
    migrator._external_access(migrator.tgt.root_id)
    assert seen() == ["their plan.pdf"]


def test_the_verifier_counts_bitports_own_link_shortcuts_as_its_own(migrator, auth, db, settings, identity, monkeypatch):
    """infinexcreation.com, 26 Dec 2026: the shortcuts made in "Shared with you by others" for outsiders' files
    opened by link read as 15 extras, so no such person could be at parity (lesson 117)."""
    import auth as auth_mod
    monkeypatch.setattr(auth_mod, "_GRANT_DOMAINS", set())
    settings.migrate_external_shares, settings.external_shares_mode = True, "access"
    src, tgt = auth.source_drive(SRC_USER), auth.target_drive(TGT_USER)
    linked = _shared_in(src, "Newa Suli.mp4", "thinkmove@gmail.com", can_share=False)
    tgt.store[linked] = dict(src.store[linked])
    migrator.run()
    assert dict(db.conn.execute("SELECT item_id, status FROM audit_log WHERE item_type='outsider_access'").fetchall()) \
        == {linked: "LINK_ACCESS"}
    r = V.run(auth, db, settings, [SRC_USER], ("drive",), progress=lambda *_: None)
    d = r["users"][SRC_USER]["drive"]
    assert not [e for e in d["extras"] if e.get("name") == "Newa Suli.mp4"], d["extras"]
    assert any("Shared with you by others" in n for n in d["notes"]), d["notes"]


def test_outsiders_files_reached_by_grant_or_link_are_verified_where_they_live(migrator, auth, db, settings, identity,
                                                                                 monkeypatch):
    """infinexcreation.com, 26 Dec 2026: an outsider's file the new account reaches by a grant or by link has no copy,
    so the copy check never attempted it and every such person read INCOMPLETE (lesson 122)."""
    import auth as auth_mod
    monkeypatch.setattr(auth_mod, "_GRANT_DOMAINS", set())
    settings.migrate_external_shares, settings.external_shares_mode = True, "access"
    src, tgt = auth.source_drive(SRC_USER), auth.target_drive(TGT_USER)
    linked = _shared_in(src, "Newa Suli.mp4", "thinkmove@gmail.com", can_share=False)
    granted = _shared_in(src, "Offer.pdf", "client@gmail.com", can_share=True)
    src.add_binary("own plan.pdf", data=b"mine")                             # the person's own file, copied as usual
    tgt.store[linked] = dict(src.store[linked])                              # opens for the new account by link
    migrator.run()
    tgt.store[granted] = {**src.store[granted], "capabilities": {"canEdit": True, "canComment": True}}
    rows = dict(db.conn.execute("SELECT item_id, status FROM audit_log WHERE item_type='outsider_access'").fetchall())
    assert rows == {linked: "LINK_ACCESS", granted: "GRANTED"}, rows

    d = V.run(auth, db, settings, [SRC_USER], ("drive",), progress=lambda *_: None)["users"][SRC_USER]["drive"]
    ext = next(c for c in d["checks"] if c["key"] == "drive.externalSharing")
    assert ext["status"] == "MATCHED" and d.get("coverageComplete") is not False, (ext, d.get("coverageComplete"))

    shortcut = next(k for k, f in tgt.store.items() if (f.get("shortcutDetails") or {}).get("targetId") == linked)
    tgt.store[shortcut]["trashed"] = True                                    # someone binned the shortcut
    d = V.run(auth, db, settings, [SRC_USER], ("drive",), progress=lambda *_: None)["users"][SRC_USER]["drive"]
    assert any("shortcut to the outsider's original" in x for f in d["differences"] for x in f.get("diffs", [])), \
        d["differences"]


def test_who_holds_nothing_but_files_of_a_partners_drive_is_finished_too(migrator, auth, db, settings, identity, monkeypatch):
    """Who may open a partner's file is the partner's to say and is not compared. With no file of their own there was no
    sharing left to compare at all, and the person was "not verified" for good, with nothing named (lesson 302)."""
    import auth as auth_mod
    monkeypatch.setattr(auth_mod, "_GRANT_DOMAINS", set())
    settings.migrate_external_shares, settings.external_shares_mode = True, "access"
    src = auth.source_drive(SRC_USER)
    fid = _shared_in(src, "Prices.pdf", "client@gmail.com", can_share=False)
    src.store[fid]["owners"], src.store[fid]["driveId"] = [], "0APartner"
    migrator.run()

    def verdict():
        r = V.run(auth, db, settings, [SRC_USER], ("drive",), progress=lambda *_: None)
        return r["verdict"], r["users"][SRC_USER]["drive"]["checked"]
    assert verdict() == ("IDENTICAL", 1)
    src.add_binary("own.pdf", data=b"mine")      # one of their own whose sharing was not compared is no proof
    migrator.run()
    monkeypatch.setattr(V.Verifier, "_sharing", lambda *a: [])
    assert verdict() == ("INCOMPLETE", 2)


def test_a_catch_up_goes_on_with_what_outsiders_share(migrator, auth, db, settings, identity, monkeypatch):
    """Played for the route without an administrator, where a first run failed for want of licences and the catch-up that
    finished it left a partner's file behind: only a first run ever looked at what outsiders share (lesson 281)."""
    import hashlib
    import auth as auth_mod
    from drive_engine import DriveMigrator
    from resilience import DailyQuotaGuard
    monkeypatch.setattr(auth_mod, "_GRANT_DOMAINS", set())
    settings.migrate_external_shares, settings.external_shares_mode = True, "access"
    src, tgt = auth.source_drive(SRC_USER), auth.target_drive(TGT_USER)
    copied = _shared_in(src, "Prices.pdf", "client@gmail.com", can_share=False)
    migrator.run()
    copy = db.get_target_id(SRC_USER, copied, "file")

    def catch_up():
        DriveMigrator(auth, db, settings, SRC_USER, TGT_USER, DailyQuotaGuard(db, TGT_USER, 10**12)).run(delta=True)
        return dict(db.conn.execute("SELECT item_id, status FROM audit_log WHERE item_type='outsider_access'").fetchall())
    shared, viewed = (_shared_in(src, n, "client@gmail.com", can_share=c) for n, c in (("Plan.pdf", True), ("Terms.pdf", False)))
    refused = _shared_in(src, "Refused.pdf", "client@gmail.com", can_share=True)
    db.log_audit(SRC_USER, refused, "outsider_access", "FAILED", "{}")
    src.shared_drives["0APartner"] = {"id": "0APartner", "name": "Partner"}      # theirs, this person works in it
    for who, role in ((SRC_USER, "writer"), ("boss@partner.example", "organizer")):
        src.add_permission("0APartner", "user", role, email=who)
    theirs = src.add_binary("Leads.pdf", "0APartner", b"leads")
    src.shared_drives["0AStopped"] = {"id": "0AStopped", "name": "MIGRATION-STAGING-alice"}      # a stopped run left it
    src.add_permission("0AStopped", "user", "organizer", email=SRC_USER)
    src.add_binary("In transit.pdf", "0AStopped", b"ours")
    src.content[copied] = b"new prices"
    src.store[copied].update(modifiedTime="2026-12-30T00:00:00Z", md5Checksum=hashlib.md5(b"new prices").hexdigest())
    assert catch_up() == {copied: "COPIED", shared: "GRANTED", viewed: "COPIED", theirs: "COPIED", refused: "FAILED"}
    assert tgt.content[copy] == b"new prices" and sorted(f["name"] for f in tgt.store.values()) == [
        "Leads.pdf", "My Drive", "Prices.pdf", "Terms.pdf"]
    calls = [c for c in src.calls if c[0].startswith("permissions")]
    assert not [c for c in calls if c[0] == "permissions.create" and c[1]["fileId"] == refused]      # once a day, not every half hour
    db.conn.execute("UPDATE audit_log SET timestamp='2026-12-01T00:00:00Z'")
    before = len(src.calls)
    assert catch_up()[refused] == "GRANTED"
    assert not [c for c in src.calls[before:] if c[0] == "permissions.list"]      # who may only look is not told who else may


def test_what_google_does_not_answer_about_an_outsiders_file_is_asked_again(migrator, auth, db, settings, identity, monkeypatch):
    """Lesson 309: no answer read as "the new account may not open it" (a copy of what it can open) and as "no room for it",
    and like a refusal none of it was asked about again for a day."""
    import auth as auth_mod
    from drive_engine import DriveMigrator
    from resilience import DailyQuotaGuard
    monkeypatch.setattr(auth_mod, "_GRANT_DOMAINS", set())
    settings.migrate_external_shares, settings.external_shares_mode = True, "access"
    src, tgt = auth.source_drive(SRC_USER), auth.target_drive(TGT_USER)
    shared = _shared_in(src, "Plan.pdf", "client@gmail.com", can_share=True)
    by_link, closed = (_shared_in(src, n, "client@gmail.com", can_share=False) for n in ("Brochure.pdf", "Terms.pdf"))
    tgt.store[by_link] = {**src.store[by_link], "ownedByMe": False}      # "anyone with the link": the new account opens it
    every_try = settings.max_retries + 1
    src.fail_next("permissions.create", 503, "backendError", every_try)
    tgt.fail_next("about.get", 503, "backendError", every_try)

    def run(delta=True):
        DriveMigrator(auth, db, settings, SRC_USER, TGT_USER, DailyQuotaGuard(db, TGT_USER, 10**12)).run(delta=delta)
        return dict(db.conn.execute("SELECT item_id, status FROM audit_log WHERE item_type='outsider_access'").fetchall())
    real, silent = tgt.files, {by_link}

    def files():
        f = real()
        if silent:
            get = f.get
            f.get = lambda fileId=None, **kw: (_ for _ in ()).throw(http_error(503, "backendError")) if fileId in silent \
                else get(fileId=fileId, **kw)
        return f
    monkeypatch.setattr(tgt, "files", files)
    assert run(delta=False) == {shared: "FAILED", by_link: "FAILED", closed: "FAILED"}
    assert not db.get_target_id(SRC_USER, by_link, "file") and not db.get_target_id(SRC_USER, closed, "file")
    silent.clear()
    assert run() == {shared: "GRANTED", by_link: "LINK_ACCESS", closed: "COPIED"}      # half an hour later, not a day
    assert not db.get_target_id(SRC_USER, by_link, "file")
