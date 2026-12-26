"""_owe_clean_mail_to_dms wrote while its read cursor was open: once another process committed, the write had to upgrade a
stale WAL snapshot and failed at once as "database is locked" (a. -> b., 7 Dec 2026, 8 shards in the mail pass)."""
from __future__ import annotations

import json
import sqlite3


def test_owed_mail_is_recorded_while_another_process_writes(gmail_migrator, db, monkeypatch):
    from config import DEFERRED_TO_DMS
    gmail_migrator._begin_split_scan()
    plan = json.dumps({"route": "DMS", "why": "no link"})
    with db.write() as conn:
        conn.executemany("INSERT INTO gmail_split_scan VALUES (?,?,?,?,?)",
                         [(gmail_migrator.source_user, gmail_migrator._split_scan_id, f"m{i}", "{}", plan)
                          for i in range(5)])
    other = sqlite3.connect(db.path, isolation_level=None)
    other.execute("CREATE TABLE IF NOT EXISTS other_shard (n INTEGER)")
    real = db.log_audit

    def log_audit(*a, **k):
        other.execute("INSERT INTO other_shard VALUES (1)")      # another shard commits between our writes
        return real(*a, **k)
    monkeypatch.setattr(db, "log_audit", log_audit)

    gmail_migrator._owe_clean_mail_to_dms()

    rows = db.conn.execute("SELECT COUNT(*) FROM audit_log WHERE status=?", (DEFERRED_TO_DMS,)).fetchone()[0]
    assert rows == 5


def test_a_shared_drive_lookup_500_is_named():
    import known_issues
    t = ('<HttpError 500 when requesting https://www.googleapis.com/drive/v3/drives?q=name+%3D+%27SEEDED-SD-4%27 '
         'returned "Internal Error". Details: "[{\'reason\': \'internalError\'}]">')
    assert known_issues.classify_failure("shared_drive", t) == "run.shared_drive_5xx"
