-- A read-only status link a client opens with no Bitport account (client_link.py). Only the SHA-256 of each
-- link's token is kept, as join codes are: the link itself is shown once, when it is made.
CREATE TABLE IF NOT EXISTS client_links (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id   INTEGER NOT NULL,
    token_sha256 TEXT NOT NULL UNIQUE,
    created_by   TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    revoked_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_client_links_account ON client_links(account_id, revoked_at);
