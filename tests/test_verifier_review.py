"""What the checks did not see: the 27 Dec 2026 code review of the verifier and the mail import (lessons 167-168)."""
import finding_repairs as F
import parity_gate
import verify_sample as V
from calendar_engine import CalendarMigrator
from mail_completion import compare_mail_counts
from tests.conftest import SRC_USER, TGT_USER
from tests.test_parity_gate import _all, _ledger


def test_a_task_the_copy_missed_is_named_and_copied(auth, db, settings, identity):
    settings.source_read_only = True
    src, tgt = auth.source_tasks(SRC_USER), auth.target_tasks(TGT_USER)
    sl = src.add_list("Work")
    from tasks_engine import TasksMigrator
    kept = src.add_task(sl, "Kept")
    TasksMigrator(auth, db, settings, SRC_USER, TGT_USER).run()
    missed, other = src.add_task(sl, "Missed"), src.add_list("Home")
    r = V.Verifier(auth, db, settings, SRC_USER, TGT_USER).tasks()
    assert {i["id"] for i in r["notCopied"]} == {missed, other} and r["checked"] == 1
    assert V.verdict_of({SRC_USER: {"tasks": r}}, ("tasks",))[0] == "DIFFERENCES"
    out = F.recopy_gone_items(auth, db, settings, SRC_USER, {"tasks": r})
    assert out["recopied"] == ["tasks"] and not out["errors"]
    r = V.Verifier(auth, db, settings, SRC_USER, TGT_USER).tasks()
    assert not r["notCopied"] and r["identical"] == 2 and kept
    assert tgt.lists


def test_an_events_files_are_carried_checked_and_put_back(auth, db, settings, identity):
    """Google drops an import's attachments unless asked to keep them; nothing said so, and nothing looked."""
    settings.source_read_only = True
    db.record_mapping(SRC_USER, "doc-s", "doc-t", "file")
    src, tgt = auth.source_calendar(SRC_USER), auth.target_calendar(TGT_USER)
    eid = src.add_event("Plan", ical="p@x", attachments=[{"fileId": "doc-s", "title": "Plan"}, {"fileId": "outside"}])
    CalendarMigrator(auth, db, settings, SRC_USER, TGT_USER).run()
    tid = db.get_target_id(SRC_USER, "primary::" + eid, "event")
    assert [a["fileId"] for a in tgt.store[tid]["attachments"]] == ["doc-t"]
    same = lambda: V.compare_event(src.store[eid], tgt.store[tid], lambda e: db.resolve_identity(e) or e,  # noqa: E731
                                   db.target_for_source_id)
    assert not [d for d in same() if d.startswith("attachments")]
    tgt.store[tid].pop("attachments")                                            # a copy made before the fix
    lost = [d for d in same() if d.startswith("attachments")]
    assert lost == ["attachments missing on the target: 1"]
    out = F.repair_calendar(auth, db, settings, SRC_USER, {"differences": [
        {"source": eid, "target": tid, "diffs": lost}]}, apply=True)
    assert out["changed"] == 1 and not out["errors"], out
    assert [a["fileId"] for a in tgt.store[tid]["attachments"]] == ["doc-t"]


def test_a_copy_that_kept_what_its_event_lost_is_brought_in_step(auth, db, settings, identity):
    """Until lesson 244 a colour, a repeat or "free" taken off an event stayed on its copy, and no catch-up looks again."""
    settings.source_read_only = True
    src, tgt = auth.source_calendar(SRC_USER), auth.target_calendar(TGT_USER)
    eid, off = src.add_event("Plan", ical="p@x"), src.add_event("Off", ical="o@x")
    CalendarMigrator(auth, db, settings, SRC_USER, TGT_USER).run()
    copy, stays = (tgt.store[db.get_target_id(SRC_USER, "primary::" + e, "event")] for e in (eid, off))
    copy.update(colorId="5", transparency="transparent", recurrence=["RRULE:FREQ=DAILY"])
    src.store[off]["status"] = "cancelled"
    check = lambda: V.Verifier(auth, db, settings, SRC_USER, TGT_USER).calendar()      # noqa: E731
    found = check()
    assert {d["source"]: len(d["diffs"]) for d in found["differences"]} == {eid: 3, off: 1}
    out = F.repair_calendar(auth, db, settings, SRC_USER, found, apply=True)
    assert out["changed"] == 1 and not out["errors"], out
    assert [d["source"] for d in check()["differences"]] == [off] and stays["status"] == "confirmed"      # a person's


def test_a_contacts_birthday_and_job_title_are_compared():
    a = {"names": [{"givenName": "A"}], "birthdays": [{"date": {"month": 5, "day": 2}}],
         "organizations": [{"name": "X", "title": "Head"}]}
    b = {"names": [{"givenName": "A"}], "organizations": [{"name": "X"}]}
    assert [d.split(":")[0] for d in V.compare_contact(a, b, lambda v: v)] == ["job titles", "birthdays"]
    assert V.compare_contact(a, a, lambda v: v) == []


def test_a_split_persons_mail_is_counted_in_their_mail_account(auth, db, settings, identity, monkeypatch):
    monkeypatch.setattr(type(db), "mail_overrides", lambda self: {SRC_USER: "mail-only@tenantb.com"})
    raw = b"Message-ID: <1@x>\r\nSubject: s\r\n\r\nhi"
    auth.source_gmail(SRC_USER).add_message(raw)
    auth.target_gmail("mail-only@tenantb.com").add_message(raw)
    out = compare_mail_counts(auth, db, settings, progress=lambda m: None, by_id=False)
    assert out["users"][0]["target"] == "mail-only@tenantb.com" and out["blocked"] == 0


def test_a_shared_drive_nobody_could_read_fails_the_gate():
    conn = _ledger(_all("a@x"), audit=[("a@x", "shared_drive", "SKIPPED_NO_READABLE_MEMBER", "nobody could read it")])
    assert parity_gate.assess(_ledger(_all("a@x")))["verdict"] == "PARITY"
    conn.execute("ALTER TABLE audit_log ADD COLUMN item_id TEXT DEFAULT 'drive-1'")
    r = parity_gate.assess(conn)
    assert r["verdict"] == "NOT_PARITY" and r["differences"][0]["kind"] == "shared_drive.not_copied"


def test_a_stopped_import_is_never_a_success(monkeypatch):
    import subprocess
    import dms_migrate
    monkeypatch.setattr(dms_migrate.time, "sleep", lambda s: None)
    monkeypatch.setattr(dms_migrate, "status", lambda *a: {"status": "Stopped"})
    monkeypatch.setattr(subprocess, "call", lambda *a, **k: 0)
    assert dms_migrate.wait_then_tally(60, 10, False) == 1
