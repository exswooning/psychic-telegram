"""Two openings of one ledger after an upgrade can both read a column as missing; the second ALTER failed with
"duplicate column name" and crashed whoever lost (seen in the full suite as a setup error)."""
import sqlite3

from db import MigrationDB


def test_a_column_another_opening_just_added_is_not_an_error(tmp_path, monkeypatch):
    path = str(tmp_path / "m.db")
    MigrationDB(path).close()
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE t2 AS SELECT * FROM identity_map")
    c.execute("DROP TABLE identity_map")
    cols = [r[1] for r in c.execute("PRAGMA table_info(t2)") if r[1] != "status_at"]
    c.execute(f"CREATE TABLE identity_map AS SELECT {', '.join(cols)} FROM t2")
    c.execute("DROP TABLE t2")
    c.commit()
    c.close()
    import db as dbmod
    real_connect = sqlite3.connect

    class Racing(sqlite3.Connection):
        def execute(self, sql, *a):
            # The race: this opening read the column as missing; another adds it just before this one's ALTER.
            if sql.startswith("ALTER TABLE identity_map ADD COLUMN status_at"):
                other = real_connect(path)
                other.execute(sql)
                other.commit()
                other.close()
            return super().execute(sql, *a)
    monkeypatch.setattr(dbmod.sqlite3, "connect", lambda *a, **k: real_connect(*a, **{**k, "factory": Racing}))
    MigrationDB(path).close()
