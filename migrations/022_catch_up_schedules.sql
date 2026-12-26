-- A migration's catch-up schedule (catch_up.py, lesson 135): a Delta with split mail, then Google's import, every N
-- hours while the client still works in the old Workspace. It stops by itself once the migration is approved or a
-- domain switch is recorded. Turning it off deletes the row.
CREATE TABLE IF NOT EXISTS catch_up_schedules (
    account_id      INTEGER PRIMARY KEY,
    every_hours     INTEGER NOT NULL CHECK (every_hours BETWEEN 1 AND 168),
    set_by          TEXT NOT NULL,
    set_at          TEXT NOT NULL,
    last_started_at TEXT,
    last_result     TEXT
);
