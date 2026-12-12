"""2 Dec 2026, a. -> b.: Drive is held to Google's ~750 GB a day (five days) while the DMS takes 37 hours, so the operator chose
to let the DMS carry every message now and repair link mail afterwards (dms_link_rewrite.py). The handoff must then not hold a
user for RUNNING (no mail pass runs first), must not read a single message, and must still hold a BLOCKED user."""
import sqlite3

import dms_handoff
import dms_pipeline
from db import MigrationDB


class NoGmail:
    def __call__(self, user):
        raise AssertionError(f"link_mail_later must not read {user}'s mail")


def _ledger(tmp_path):
    db = MigrationDB(str(tmp_path / "ledger.db"))
    for email, status in (("a@s", "RUNNING"), ("b@s", "DONE"), ("c@s", "BLOCKED")):
        db.conn.execute("INSERT INTO identity_map(source_email, target_email, entity_type, status) VALUES (?,?,?,?)",
                        (email, email.replace("@s", "@t"), "user", status))
    db.conn.commit()
    return db


def test_running_users_go_and_no_message_is_read(tmp_path):
    db = _ledger(tmp_path)
    held, notes = dms_handoff.assess(db.conn, NoGmail(), link_mail_later=True)
    assert set(notes) == {"a@s", "b@s"}                      # both carried, each with the reason named
    assert all(dms_handoff.LINK_LATER_NOTE == n for n in notes.values())
    assert list(held) == ["c@s"] and "cannot receive mail" in held["c@s"]


def test_the_default_still_holds_a_running_user(tmp_path):
    db = _ledger(tmp_path)

    class Empty:
        def __call__(self, user):
            class G:
                def users(s): return s
                def messages(s): return s
                def list(s, **k): s._r = {"messages": []}; return s
                def execute(s): return s._r
            return G()
    held, _ = dms_handoff.assess(db.conn, Empty())
    assert "a@s" in held and held["a@s"].startswith("status RUNNING")


def test_only_users_restricts_the_map(tmp_path, monkeypatch):
    ident = tmp_path / "identities.csv"
    ident.write_text("source_email,target_email,password\na@s,a@t,x\nb@s,b@t,x\nc@s,c@t,x\n")
    ready = tmp_path / "ready.csv"
    assert dms_pipeline.ready_identities(str(ident), {"c@s": "held"}, str(ready)) == 2
