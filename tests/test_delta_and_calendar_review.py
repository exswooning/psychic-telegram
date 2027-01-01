"""Bugs the 27 Dec 2026 code review found in the Delta and the calendar copy (lessons 161-164)."""
import copy
from types import SimpleNamespace

import pytest

import main
import user_claims
from calendar_engine import CalendarMigrator
from gmail_engine import GmailMigrator
from tests.conftest import SRC_USER, TGT_USER


def _state(db):
    return tuple(db.conn.execute("SELECT status, services_done FROM identity_map WHERE source_email=?", (SRC_USER,)).fetchone())


@pytest.fixture
def unfinished(auth, db, settings, identity, monkeypatch):
    """Somebody whose first migration was cut short, with four emails of which a Delta's last two days hold one."""
    settings.user_workers = 1
    src = auth.source_gmail(SRC_USER)
    for n in range(4):
        src.add_message(f"Message-ID: <m{n}@t>\r\nSubject: s{n}\r\n\r\nbody {n}".encode())
    listing = GmailMigrator._iter_messages
    monkeypatch.setattr(GmailMigrator, "_iter_messages", lambda self, q: (
        r for i, r in enumerate(listing(self, "")) if i == 0 or "newer_than" not in q))
    db.set_identity_status(SRC_USER, "INTERRUPTED")


def test_a_delta_never_marks_an_unfinished_mailbox_done(auth, db, settings, unfinished):
    """Lesson 161: a two-day Delta on an interrupted person read one email of four and marked mail done, so the full
    run after it skipped them and three emails never came."""
    settings.mail_only_with_links = True      # Google's import brings the rest, by days of its own
    out = main.run_batch(auth, db, settings, {"gmail"}, True, 2)
    assert out[0]["status"] == "INTERRUPTED" and _state(db) == ("INTERRUPTED", "")
    settings.mail_only_with_links = False
    main.run_batch(auth, db, settings, {"gmail"}, False, 0)
    assert len(auth.target_gmail(TGT_USER).messages) == 4 and _state(db) == ("DONE", "gmail")
    assert main.run_batch(auth, db, settings, {"gmail"}, True, 2)[0]["status"] == "DONE"      # a finished one stays so


@pytest.mark.parametrize("service", ["gmail", "calendar"])
def test_a_catch_up_finishes_whom_the_first_run_did_not_where_bitport_migrates_all_mail(auth, db, settings, unfinished, service, monkeypatch):
    """Lesson 274: without an administrator nobody comes to start a full run for whoever signed in late, or again. Until they
    did, every catch-up brought two days of their mail and calendar and the rest stayed behind."""
    read = []
    monkeypatch.setattr(main, "CalendarMigrator", lambda *a: SimpleNamespace(
        run=lambda delta, updated_min: read.append((delta, bool(updated_min))) or {"events": 1}))
    for _ in range(2):
        assert main.run_batch(auth, db, settings, {service}, True, 2)[0]["status"] == "DONE"
        assert _state(db) == ("DONE", service)
    if service == "gmail":
        assert len(auth.target_gmail(TGT_USER).messages) == 4
    else:
        assert read == [(False, False), (True, True)]      # once whole, then the last days only


def _calendar(auth, db, settings):
    return CalendarMigrator(auth, db, settings, SRC_USER, TGT_USER)


def test_an_edit_reaches_the_events_copy_on_every_calendar(auth, db, settings, identity):
    """Lesson 163: one event has one id on every calendar; the first copy's stamp hid the edit from the second."""
    m = _calendar(auth, db, settings)
    ev = {"id": "e1", "iCalUID": "e1@x", "summary": "Plan", "updated": "2026-12-01T00:00:00Z", "location": "Room 1",
          "start": {"dateTime": "2026-12-05T09:00:00Z"}, "end": {"dateTime": "2026-12-05T10:00:00Z"}}
    patched = []
    m._patch = m._write_event = None
    m._write_event = lambda item, body, cal: {"id": "copy-on-" + cal}
    m._copy_now = lambda target_id, cal: {"id": target_id}
    m._retry = lambda fn, label=None: patched.append(1) or {}
    for src_cal, tgt_cal in (("primary", "primary"), ("team", "team-t")):
        m.migrate_event(copy.deepcopy(ev), tgt_cal, src_cal)
    patched.clear()
    edited = {k: v for k, v in ev.items() if k != "location"} | {"updated": "2026-12-02T00:00:00Z"}
    for src_cal, tgt_cal in (("primary", "primary"), ("team", "team-t")):
        m.migrate_event(copy.deepcopy(edited), tgt_cal, src_cal)
    assert m.stats["updated"] == 2 and len(patched) == 2
    m.migrate_event(copy.deepcopy(edited), "team-t", "team")
    assert m.stats["updated"] == 2


class _Target:
    """An all-day daily series on the target, as events.instances and events.patch answer for it."""
    def __init__(self):
        self.days = {f"i{d}": {"id": f"i{d}", "originalStartTime": {"date": f"2026-12-{d:02d}"}} for d in range(1, 9)}
        self.patched = []

    def events(self):
        return self

    def instances(self, originalStart=None, **kw):
        return _Do(lambda: {"items": list(self.days.values())})

    def get(self, eventId, **kw):
        return _Do(lambda: self.days[eventId])

    def patch(self, eventId, body, **kw):
        return _Do(lambda: self.patched.append((eventId, body)) or {"id": eventId})


class _Do:
    def __init__(self, fn):
        self.execute = fn


def test_a_moved_all_day_occurrence_changes_that_day_and_again_when_moved_again(auth, db, settings, identity):
    """Lesson 162: with no time to ask by, every occurrence came back and the first day of the series was changed."""
    m = _calendar(auth, db, settings)
    m.tgt = _Target()
    db.record_mapping(SRC_USER, "primary::series", "series-t", "event")
    moved = {"id": "series_20261205", "recurringEventId": "series", "originalStartTime": {"date": "2026-12-05"},
             "summary": "Leave", "start": {"date": "2026-12-06"}, "end": {"date": "2026-12-07"},
             "updated": "2026-12-01T00:00:00Z"}
    m.migrate_event(dict(moved))
    assert [p[0] for p in m.tgt.patched] == ["i5"] and m.stats["exceptions"] == 1
    m.migrate_event(dict(moved))
    assert len(m.tgt.patched) == 1
    m.migrate_event(dict(moved, start={"date": "2026-12-08"}, updated="2026-12-03T00:00:00Z"))
    assert m.tgt.patched[1][0] == "i5" and m.tgt.patched[1][1]["start"] == {"date": "2026-12-08"}


def test_a_claim_done_for_drive_does_not_skip_the_mail_pass(tmp_path, monkeypatch):
    """Lesson 164: an ordered run on several machines claimed each person DONE after Drive and skipped their mail."""
    import control_plane_db as cpdb
    from db import MigrationDB
    monkeypatch.setenv("MIGRATION_DB", str(tmp_path / "cp.db"))
    MigrationDB(str(tmp_path / "cp.db"))
    cpdb.apply_migrations()
    assert user_claims.acquire(7, "a@x", node="alpha", services="drive")[0]
    user_claims.finish(7, "a@x", node="alpha")
    assert not user_claims.acquire(7, "a@x", node="alpha", services="drive")[0]
    assert not user_claims.acquire(7, "a@x", node="beta", services="gmail")[0]
    assert user_claims.acquire(7, "a@x", node="alpha", services="gmail")[0]
    user_claims.finish(7, "a@x", node="alpha")
    assert not user_claims.acquire(7, "a@x", node="alpha", services="drive,gmail")[0]
