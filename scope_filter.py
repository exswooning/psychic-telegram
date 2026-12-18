"""
scope_filter.py -- migrate only part of a tenant's history: mail and calendar between two dates.

A customer often wants "the last N years". The window is saved in the account's own ledger when a migration starts
with MIGRATE_SINCE / MIGRATE_UNTIL (YYYY-MM-DD; an empty value clears it), and every reader of the source applies the
same window -- the mail engine's listing, the tally's counts and the one-to-one check's inventory -- so a message
outside it is excluded by choice on every side, never read as missing. Unset, nothing changes.

Mail: Gmail's own after:/before: terms. Calendar: events that end on or after SINCE and start before UNTIL
(timeMin/timeMax). Drive is deliberately not filtered: a file outside a window still has folders, shares and links
pointing at it, and leaving it behind breaks them.
"""
from __future__ import annotations

import datetime as dt
import os

ENV = {"since": "MIGRATE_SINCE", "until": "MIGRATE_UNTIL"}


def _date(value):
    value = (value or "").strip()
    return dt.date.fromisoformat(value) if value else None


def ensure(conn) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS scope_filter (key TEXT PRIMARY KEY, value TEXT)")


def save_from_env(conn, environ=os.environ) -> dict | None:
    """Record the window a run was started with; an env var set to '' clears that bound. Untouched when unset."""
    if not any(k in environ for k in ENV.values()):
        return None
    ensure(conn)
    for key, var in ENV.items():
        if var in environ:
            value = _date(environ[var])
            conn.execute("INSERT OR REPLACE INTO scope_filter VALUES (?,?)", (key, value.isoformat() if value else ""))
    conn.commit()
    return load(conn)


def load(conn) -> dict:
    """{'since': date|None, 'until': date|None} -- the window every reader applies."""
    try:
        rows = dict(conn.execute("SELECT key, value FROM scope_filter").fetchall())
    except Exception:      # noqa: BLE001 - no table: no window
        rows = {}
    return {k: _date(rows.get(k)) for k in ENV}


def gmail_query(query: str, window: dict) -> str:
    terms = []
    if window.get("since"):
        terms.append(f"after:{window['since']:%Y/%m/%d}")
    if window.get("until"):
        terms.append(f"before:{window['until']:%Y/%m/%d}")
    return " ".join(t for t in [query or "", *terms] if t)


def calendar_kwargs(window: dict) -> dict:
    out = {}
    if window.get("since"):
        out["timeMin"] = f"{window['since']:%Y-%m-%d}T00:00:00Z"
    if window.get("until"):
        out["timeMax"] = f"{window['until']:%Y-%m-%d}T00:00:00Z"
    return out


def describe(window: dict) -> str | None:
    if not (window.get("since") or window.get("until")):
        return None
    return ("mail and calendar " + (f"from {window['since']}" if window.get("since") else "")
            + (" " if window.get("since") and window.get("until") else "")
            + (f"before {window['until']}" if window.get("until") else "") + "; Drive in full")
