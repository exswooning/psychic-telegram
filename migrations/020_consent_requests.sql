-- A migration's consent checklist, sent by the operator and approved or disapproved by a supervisor (a superadmin)
-- before the guided setup lets anything be connected. Every request is kept: the newest one per account is its state.
CREATE TABLE IF NOT EXISTS consent_requests (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id    INTEGER NOT NULL,
    requested_by  TEXT    NOT NULL,
    requested_at  TEXT    NOT NULL,
    items         TEXT    NOT NULL,          -- JSON list of {title, detail} the operator ticked
    note          TEXT,
    status        TEXT    NOT NULL DEFAULT 'pending',   -- pending | approved | disapproved
    decided_by    TEXT,
    decided_at    TEXT,
    decision_note TEXT
);
CREATE INDEX IF NOT EXISTS consent_requests_account ON consent_requests(account_id, id);
CREATE INDEX IF NOT EXISTS consent_requests_status ON consent_requests(status);
