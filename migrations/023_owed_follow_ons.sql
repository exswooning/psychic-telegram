-- What a cleanly finished job still owes (follow_ons.py, lesson 129): each follow-on is written before the job's slot
-- is freed and marked when it has started, so an API that dies in between starts it on its next start-up.
CREATE TABLE IF NOT EXISTS owed_follow_ons (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id  INTEGER,
    after_job   TEXT NOT NULL,
    kind        TEXT NOT NULL,
    owed_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    started_at  TEXT,
    detail      TEXT
);
CREATE INDEX IF NOT EXISTS ix_owed_follow_ons_pending ON owed_follow_ons(started_at);
