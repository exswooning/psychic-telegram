"""The User map: one migration's identity map, edited by hand, with mail able to go to its own
account (22 Dec 2026)."""
import sqlite3

import pytest

from db import MigrationDB, bulk_seed_identities, split_refusal
from tests.test_control_plane import ADMIN, cp  # noqa: F401 -- cp is a fixture

REASON = {"reason": "hand-drawn wires"}


def _setup(cp, monkeypatch, tmp_path):
    import api_server
    import job_admission
    cp.post("/api/v2/auth/signup", json={"email": "map@example.com", "password": "hunter22222", "name": "Map User"})
    aid = cp.get("/api/v2/auth/me", headers=ADMIN).json()["id"]
    path = str(tmp_path / "ledger.db")
    db = MigrationDB(path)
    bulk_seed_identities(db, [("a@s.com", "a@t.com"), ("b@s.com", "b@t.com")])
    monkeypatch.setattr(api_server, "_ledger_path", lambda _aid: path)
    monkeypatch.setattr(job_admission, "list_active", lambda: [])
    return aid, path, db


def _post(cp, aid, *pairs):
    return cp.post("/api/v2/identities/map", headers=ADMIN, json={**REASON, "account_id": aid, "pairs": list(pairs)})


def _state(path):
    with sqlite3.connect(path) as c:
        return ({s: t for s, t in c.execute("SELECT source_email, target_email FROM identity_map")},
                {s: t for s, t in c.execute("SELECT source_email, target_email FROM mail_target_map")})


def test_people_and_their_mail_are_mapped_by_hand(cp, monkeypatch, tmp_path):  # noqa: F811
    aid, path, _ = _setup(cp, monkeypatch, tmp_path)
    r = _post(cp, aid, {"source": "a@s.com", "target": "boss@t.com"},           # re-pointed
                       {"source": "b@s.com", "target": ""},                     # left out
                       {"source": "C@s.com", "target": "c@t.com", "mail": "inbox@t.com"})   # mail apart
    assert r.json()["ok"] is True, r.text
    assert _state(path) == ({"a@s.com": "boss@t.com", "c@s.com": "c@t.com"}, {"c@s.com": "inbox@t.com"})
    rows = {x["source_email"]: x for x in cp.get(f"/api/v2/identities/map?account_id={aid}", headers=ADMIN).json()["rows"]}
    assert rows["c@s.com"]["mail_email"] == "inbox@t.com" and rows["a@s.com"]["mail_email"] is None

    assert _post(cp, aid, {"source": "c@s.com", "mail": ""}).json()["ok"] is True   # mail back with the rest
    assert _state(path)[1] == {}


def test_refused_for_someone_already_migrated_while_a_job_runs_or_for_a_non_address(cp, monkeypatch, tmp_path):  # noqa: F811
    aid, path, db = _setup(cp, monkeypatch, tmp_path)
    db.record_mapping("a@s.com", "m1", "tm1", "message")
    r = _post(cp, aid, {"source": "a@s.com", "mail": "inbox@t.com"})
    assert r.json()["ok"] is False and "already migrated" in r.text
    assert _post(cp, aid, {"source": "b@s.com", "mail": "nobody"}).json()["ok"] is False

    import job_admission
    monkeypatch.setattr(job_admission, "list_active", lambda: [{"account_id": aid}])
    busy = _post(cp, aid, {"source": "b@s.com", "target": "z@t.com"})
    assert busy.json()["ok"] is False and "running" in busy.text
    assert _state(path) == ({"a@s.com": "a@t.com", "b@s.com": "b@t.com"}, {})


def test_who_is_not_in_the_migration_is_on_the_map_and_can_be_added(cp, monkeypatch, tmp_path):  # noqa: F811
    """Lesson 222: the page listed only who is in the migration, so a new colleague could not be added there."""
    import cutover
    import switch_addresses
    aid, path, _ = _setup(cp, monkeypatch, tmp_path)
    monkeypatch.setattr(cutover, "HERE", tmp_path)
    monkeypatch.setattr(cutover, "_config", lambda _aid: {"source": "s.com"})
    looked = []
    monkeypatch.setattr(switch_addresses, "note", looked.append)

    def noted(address, to, of="", group=False, seen="2026-12-31"):
        return {address: {"of": of or address, "group": group, "to": to, "seen": seen}}
    switch_addresses._save(aid, domain="s.com", at="2026-12-31T06:00:00Z", joined=["nina@s.com"], addresses={
        **noted("a@s.com", "a@t.com"), **noted("nina@s.com", None), **noted("team@s.com", None, group=True),
        **noted("sales@s.com", "a@t.com", of="a@s.com"), **noted("bea@s.com", "b@t.com"),      # b@, renamed there since
        **noted("gone@s.com", None, seen="2026-12-29")})

    def out():
        rows = cp.get(f"/api/v2/identities/map?account_id={aid}", headers=ADMIN).json()["rows"]
        return [r["source_email"] for r in rows if not r["target_email"]]
    assert out() == ["nina@s.com"]
    assert _post(cp, aid, {"source": "nina@s.com", "target": "nina@t.com"}).json()["ok"] is True
    assert out() == [] and looked == [aid]                                     # and the problem that named her can close
    assert _post(cp, aid, {"source": "a@s.com", "target": ""}).json()["ok"] is True
    assert out() == ["a@s.com"]                                                # taken out by hand: can be brought back
    switch_addresses._save(aid, domain="before-the-switch.com")
    assert out() == []


def test_who_lost_their_new_account_can_be_given_another(cp, monkeypatch, tmp_path):  # noqa: F811
    """Lesson 226: their account in the new Workspace was deleted. Nothing they had there is left to stand in the way."""
    aid, path, db = _setup(cp, monkeypatch, tmp_path)
    for who in ("a@s.com", "b@s.com"):
        db.record_mapping(who, f"m-{who}", "tm", "message")
        db.mark_services_done(who, {"gmail"})
    with db.write() as c:
        c.execute("UPDATE identity_map SET entity_type='left', notes='a@t.com was deleted in the new Workspace' "
                  "WHERE source_email='a@s.com'")
        c.execute("UPDATE identity_map SET entity_type='left', notes='b@s.com is switched off in the old Workspace' "
                  "WHERE source_email='b@s.com'")
    rows = {x["source_email"]: x for x in cp.get(f"/api/v2/identities/map?account_id={aid}", headers=ADMIN).json()["rows"]}
    assert rows["a@s.com"]["status"] == rows["b@s.com"]["status"] == "LEFT OUT"

    refused = _post(cp, aid, {"source": "b@s.com", "target": "z@t.com"})      # their account is there, with all they had
    assert refused.json()["ok"] is False and "already migrated" in refused.text
    assert _post(cp, aid, {"source": "a@s.com", "target": "a@t.com"}).json()["ok"] is True          # nothing changed
    assert db.mapped_ids("a@s.com", ("message",))
    assert _post(cp, aid, {"source": "a@s.com", "mail": "inbox@t.com"}).json()["ok"] is False       # only another account
    moved = _post(cp, aid, {"source": "a@s.com", "target": "anna@t.com"})
    assert moved.json()["ok"] is True, moved.text
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT target_email, entity_type FROM identity_map WHERE source_email='a@s.com'").fetchone() == (
            "anna@t.com", "user")
        assert c.execute("SELECT source_user FROM id_mapping").fetchall() == [("b@s.com",)]
    assert MigrationDB(path).services_done("a@s.com") == set()                # the next run migrates them from the start


def _split(tmp_path):
    path = str(tmp_path / "l.db")
    db = MigrationDB(path)
    bulk_seed_identities(db, [("a@s.com", "a@t.com"), ("b@s.com", "b@t.com")])
    with db.write() as c:
        c.execute("INSERT INTO mail_target_map VALUES ('a@s.com', 'inbox@t.com')")
    return db, path


def test_a_split_persons_mail_goes_only_to_their_mail_account(tmp_path, settings, auth):
    import gmail_engine
    db, _ = _split(tmp_path)
    assert db.mail_target("a@s.com") == "inbox@t.com" and db.mail_target("b@s.com") == "b@t.com"
    gmail_engine.GmailMigrator(auth, db, settings, "a@s.com", "inbox@t.com")      # the right mailbox
    with pytest.raises(RuntimeError, match="does not handle a person split"):
        gmail_engine.GmailMigrator(auth, db, settings, "a@s.com", "a@t.com")      # a tool that only knows one
    assert "a@s.com" in split_refusal(db, ["a@s.com", "b@s.com"], "reset_target")
    assert split_refusal(db, ["b@s.com"], "reset_target") is None


def test_googles_mail_import_is_given_the_mail_account(tmp_path, monkeypatch):
    import dms_migrate
    _, path = _split(tmp_path)
    monkeypatch.setenv("MIGRATION_DB", path)
    monkeypatch.delenv("BITPORT_LEDGER", raising=False)
    rows = open(dms_migrate.ledger_identities(str(tmp_path / "out"))).read().splitlines()
    assert "a@s.com,inbox@t.com" in rows and "b@s.com,b@t.com" in rows


def test_the_run_puts_a_split_persons_mail_and_drive_in_different_accounts(auth, db, settings, monkeypatch):
    """Real engines on the fakes: Drive to the person's account, mail to their mail account."""
    import main
    from tests.conftest import SRC_USER, TGT_USER
    bulk_seed_identities(db, [(SRC_USER, TGT_USER)])
    with db.write() as c:
        c.execute("INSERT INTO mail_target_map VALUES (?, 'inbox@tenantb.com')", (SRC_USER,))
    settings.transfer_mode = "server_side"
    auth.source_drive(SRC_USER).add_binary("a.pdf", data=b"x" * 100)
    auth.source_gmail(SRC_USER).add_message(b"Message-ID: <m1@x>\r\nSubject: hi\r\n\r\nbody")
    main.migrate_user(auth, db, settings, SRC_USER, TGT_USER, {"drive", "gmail"}, False, 0)

    assert auth.target_drive(TGT_USER).by_name("a.pdf")
    assert len(auth.target_gmail("inbox@tenantb.com").messages) == 1
    assert not auth.target_gmail(TGT_USER).messages


def test_mail_account_is_the_override_else_the_default_and_safe_on_stand_ins(tmp_path):
    from unittest.mock import MagicMock
    from db import MigrationDB, mail_account
    db = MigrationDB(str(tmp_path / "m.db"))
    db.conn.execute("INSERT INTO identity_map (source_email, target_email, entity_type) VALUES (?,?,?)",
                    ("a@old.com", "a@new.com", "user"))
    db.conn.execute("INSERT INTO mail_target_map (source_email, target_email) VALUES (?,?)",
                    ("a@old.com", "inbox@new.com"))
    db.conn.commit()
    assert mail_account(db, "A@old.com", "a@new.com") == "inbox@new.com"
    assert mail_account(db, "b@old.com", "b@new.com") == "b@new.com"
    # A stand-in ledger (a test fake, a read-only shim) has no mail map: everyone's mail stays with the rest.
    assert mail_account(object(), "a@old.com", "a@new.com") == "a@new.com"
    assert mail_account(MagicMock(), "a@old.com", "a@new.com") == "a@new.com"


def test_mail_repairs_write_a_split_persons_mail_to_their_mail_account(tmp_path, monkeypatch):
    import json as _json
    import gmail_engine
    import repair
    from types import SimpleNamespace
    from db import MigrationDB
    db = MigrationDB(str(tmp_path / "m.db"))
    db.conn.execute("INSERT INTO identity_map (source_email, target_email, entity_type) VALUES ('a@old.com','a@new.com','user')")
    db.conn.execute("INSERT INTO mail_target_map VALUES ('a@old.com','inbox@new.com')")
    db.conn.commit()
    db.record_mapping("a@old.com", "F", "tF", "file")
    db.log_audit("a@old.com", "m1", "link_pending", "LINK_PENDING", _json.dumps(["F"]))
    seen = []

    class GM:
        def __init__(self, auth, db, st, source, target): seen.append(target); self.stats = {"links_rewritten": 0, "inserted": 0}
        def sync_labels(self): pass
        def _migrate_one_message(self, ref): pass
    monkeypatch.setattr(gmail_engine, "GmailMigrator", GM)
    out = repair.relink_pending_mail(None, db, SimpleNamespace(dry_run=False), apply=True)
    assert seen == ["inbox@new.com"] and not out["errors"], out
