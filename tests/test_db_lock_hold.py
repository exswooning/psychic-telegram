"""A long ledger write names its holder; writers wait two minutes, not thirty seconds."""
import logging
import sqlite3
import threading

import db as dbmod


def test_a_slow_write_logs_its_holder(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(dbmod, "SLOW_HOLD_SEC", 0.0)
    d = dbmod.MigrationDB(str(tmp_path / "l.db"))
    with caplog.at_level(logging.WARNING, logger="db"):
        with d.write() as c:
            c.execute("CREATE TABLE IF NOT EXISTS t (x)")
    assert any("ledger write lock held" in r.getMessage() and "test_a_slow_write_logs_its_holder" in r.getMessage()
               for r in caplog.records)


def test_writers_wait_two_minutes(tmp_path):
    d = dbmod.MigrationDB(str(tmp_path / "l.db"))
    assert d.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 120000


def test_a_new_ledger_waits_for_whoever_else_is_opening_it(tmp_path):
    """Turning a file to WAL does not wait by itself: of several that opened a new ledger at once one was refused (lesson 264)."""
    path = str(tmp_path / "new.db")
    other = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    other.execute("BEGIN IMMEDIATE")
    threading.Timer(0.2, other.execute, ["COMMIT"]).start()
    assert dbmod.MigrationDB(path).conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
