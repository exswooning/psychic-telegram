"""
client_link.py -- a read-only status link for the client: the migration's progress in plain words, opened with no
Bitport account (GET /api/v2/client-status/<token>; made and turned off on the Migration page).

The page shows only what a client may see of status_view's answer -- the headline, each stage's progress, how many
files, folders and emails have moved -- and nothing else: no addresses, no domains, no names, no technical detail.
status_view keeps the "how" out already; the per-account list, the domains and the activity are dropped here.

A link is a 32-byte random token; only its SHA-256 is kept (as join codes are), so a link is shown once, when it is
made, and a lost one is replaced by making another. Turning links off revokes every link of the migration.
"""
from __future__ import annotations

import hashlib
import html
import os
import secrets

import control_plane_db as cpdb

PATH = "/api/v2/client-status/"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create(account_id: int, by: str) -> str:
    token = secrets.token_urlsafe(32)
    with cpdb.rw() as c:
        c.execute("INSERT INTO client_links(account_id, token_sha256, created_by) VALUES (?,?,?)",
                  (account_id, _hash(token), by))
    return token


def url(token: str) -> str:
    """The link to hand the client, on the box's public address: BITPORT_CLIENT_ORIGIN (on l3novo the Funnel address,
    set once its client-status path is public), else BITPORT_PUBLIC_ORIGIN. With neither, only the path: the page
    cannot be opened from outside yet, and the Migration page says so."""
    origin = os.getenv("BITPORT_CLIENT_ORIGIN", "").strip() or os.getenv("BITPORT_PUBLIC_ORIGIN", "").strip()
    return origin.rstrip("/") + PATH + token


def account_for(token: str) -> int | None:
    if not token or len(token) > 100:
        return None
    with cpdb.ro() as c:
        r = c.execute("SELECT account_id FROM client_links WHERE token_sha256=? AND revoked_at IS NULL",
                      (_hash(token),)).fetchone()
    return r[0] if r else None


def links(account_id: int) -> list[dict]:
    with cpdb.ro() as c:
        return [dict(r) for r in c.execute("SELECT id, created_by, created_at FROM client_links "
                                           "WHERE account_id=? AND revoked_at IS NULL ORDER BY id", (account_id,))]


def revoke(account_id: int) -> int:
    with cpdb.rw() as c:
        return c.execute("UPDATE client_links SET revoked_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
                         "WHERE account_id=? AND revoked_at IS NULL", (account_id,)).rowcount


STYLE = ("body{font:16px/1.45 system-ui,sans-serif;max-width:36em;margin:3em auto;padding:0 1em;color:#1f2328}"
         "h1{font-size:1.4em}.head{font-size:1.15em;font-weight:600}ul{list-style:none;padding:0}"
         "li{margin:1.1em 0}li span{float:right;color:#59636e}small{display:block;color:#59636e}"
         ".bar{height:8px;background:#e6e9ec;border-radius:4px;margin:.35em 0;overflow:hidden}"
         ".bar i{display:block;height:100%;background:#0969da}.done .bar i{background:#1a7f37}.when{color:#59636e}")


def _shell(body: str) -> str:
    return ("<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            "<meta name=robots content=noindex><meta http-equiv=refresh content=300>"
            f"<title>Migration status</title><style>{STYLE}</style><body><h1>Your migration</h1>{body}</html>")


def page(view: dict | None) -> str:
    """The client's page from status_view.build's answer; None for a link that is unknown or turned off."""
    if view is None:
        return _shell("<p>This link is not active. Ask your migration contact for a new one.</p>")
    e = html.escape
    rows = []
    for s in view.get("stages") or []:
        done, total = int(s.get("done") or 0), int(s.get("total") or 0)
        pct = round(100 * min(done, total) / total) if total else 0
        rows.append(f"<li class='{e(str(s.get('state') or ''))}'><b>{e(str(s.get('title') or ''))}</b>"
                    f"<span>{done:,} of {total:,}</span><div class=bar><i style='width:{pct}%'></i></div>"
                    + (f"<small>{e(str(s['detail']))}</small>" if s.get("detail") else "") + "</li>")
    c = view.get("counts") or {}
    when = e(str(view.get("generatedAt") or ""))
    return _shell(
        f"<p class=head>{e(str((view.get('headline') or {}).get('text') or ''))}</p><ul>{''.join(rows)}</ul>"
        f"<p>So far: {int(c.get('files') or 0) + int(c.get('folders') or 0):,} files and folders, "
        f"{int(c.get('emails') or 0):,} emails.</p>"
        f"<p class=when>Updated <time datetime='{when}'>{when}</time>. This page refreshes itself every five "
        "minutes.</p><script>for(const t of document.querySelectorAll('time'))"
        "t.textContent=new Date(t.dateTime).toLocaleString()</script>")
