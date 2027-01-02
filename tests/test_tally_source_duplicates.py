"""A mailbox whose source repeats Message-IDs is whole with that many fewer on the target (Google's import keeps one of
each). The tally reads mail_completion's finding instead of calling it short (7 users, a. -> b., 13 Dec 2026)."""
import json

import tally
from db import MigrationDB


def _row(src, tgt, explained=0):
    return {"user": "p@a.test", "target_user": "p@b.test", "skipped": {},
            "explained": {"mail": explained},
            "source": {"counts": {"mail": src}, "errors": {}}, "target": {"counts": {"mail": tgt}, "errors": {}}}


def test_repeated_message_ids_are_not_missing_mail():
    assert tally.aggregate([_row(100, 98)])["services"]["mail"]["parity"] < 1
    out = tally.aggregate([_row(100, 98, explained=2)])
    assert out["services"]["mail"]["parity"] == 1.0 and not out["worst"]


def test_the_newest_count_check_names_them_old_reports_by_their_note(tmp_path):
    db = MigrationDB(str(tmp_path / "l.db"))
    db.conn.execute("CREATE TABLE IF NOT EXISTS mail_count_checks (checked_at TEXT, report TEXT)")
    old = {"users": [{"source": "p@a.test", "verdict": "SOURCE_DUPLICATES",
                      "note": "2 source message(s) repeat another's Message-ID; Google's import keeps one of each"},
                     {"source": "q@a.test", "verdict": "SOURCE_DUPLICATES", "duplicates": 5}]}
    new = {"users": [{"source": "q@a.test", "verdict": "COUNTS_MATCH"}]}
    db.conn.execute("INSERT INTO mail_count_checks VALUES ('2026-12-13T00:00:00Z', ?)", (json.dumps(old),))
    db.conn.execute("INSERT INTO mail_count_checks VALUES ('2026-12-14T00:00:00Z', ?)", (json.dumps(new),))
    db.conn.commit()
    assert tally.source_duplicates(db) == {"p@a.test": 2}       # q's newest check found none
