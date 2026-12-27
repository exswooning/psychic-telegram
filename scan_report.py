"""
scan_report.py -- the free pre-migration scan, as a report a customer can read before anything moves.

Built from what `main.py discover --include-mail` already records per source user (the `discovery` table): files,
folders, Google-native documents, shortcuts, folder depth, bytes, the largest file, Docs past the export ceiling,
messages, threads, labels, an estimated duration and a histogram of file types. Nothing is read from Google here and
nothing is written to either tenant.

    python scan_report.py --account-id 7                # writes logs/<account>/scan-report.html and .json
    python scan_report.py --account-id 7 --out /tmp/x   # another directory

What only a person can move is named by type (Sites, My Maps, Jamboard files -- no API copies them), with Forms (copied,
but their responses Sheet is relinked by hand) and Google Photos (Google closed the library to apps on 31 Mar 2025).
"""
from __future__ import annotations

import argparse
import html
import json
import os
import sqlite3
from collections import Counter

HAND_WORK = {
    "application/vnd.google-apps.site": ("Google Sites", "no API reads or writes a site; the owner republishes it"),
    "application/vnd.google-apps.map": ("My Maps", "no API copies a map; the owner exports KML and imports it"),
    "application/vnd.google-apps.jam": ("Jamboard files", "Jamboard closed on 31 Dec 2024; remaining Jams became PDFs"),
    "application/vnd.google-apps.form": ("Google Forms", "rebuilt automatically; the responses Sheet is relinked by hand"),
}
FRIENDLY = {
    "application/vnd.google-apps.document": "Google Docs", "application/vnd.google-apps.spreadsheet": "Google Sheets",
    "application/vnd.google-apps.presentation": "Google Slides", "application/vnd.google-apps.form": "Google Forms",
    "application/vnd.google-apps.drawing": "Google Drawings", "application/vnd.google-apps.script": "Apps Script",
    "application/vnd.google-apps.shortcut": "Shortcuts", "application/vnd.google-apps.folder": "Folders",
    "application/pdf": "PDF", "image/jpeg": "JPEG images", "image/png": "PNG images", "video/mp4": "MP4 video",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "Word (.docx)",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "Excel (.xlsx)",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "PowerPoint (.pptx)",
    "application/msword": "Word (.doc)", "application/vnd.ms-excel": "Excel (.xls)", "application/zip": "ZIP archives",
    "text/plain": "Text files", "audio/mpeg": "MP3 audio",
}


def latest_scans(conn) -> list[dict]:
    """Each user's newest scan."""
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT d.* FROM discovery d JOIN (SELECT source_user, MAX(scanned_at) m FROM discovery GROUP BY source_user) l "
        "ON d.source_user = l.source_user AND d.scanned_at = l.m ORDER BY d.source_user").fetchall()
    return [dict(r) for r in rows]


def shared_drives(conn) -> list[dict]:
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM discovery_shared_drives ORDER BY total_bytes DESC")]
    except sqlite3.OperationalError:      # no shared-drive scan recorded
        return []


def summarise(scans: list[dict], drives: list[dict] | None = None) -> dict:
    mimes: Counter = Counter()
    for s in scans:
        try:
            mimes.update(json.loads(s.get("mime_histogram") or "{}"))
        except ValueError:
            pass
    total = lambda k: sum(int(s.get(k) or 0) for s in scans)      # noqa: E731
    hand = {label: {"count": mimes.get(m, 0), "why": why,
                    "users": sorted(s["source_user"] for s in scans
                                    if json.loads(s.get("mime_histogram") or "{}").get(m))}
            for m, (label, why) in HAND_WORK.items()}
    largest = max(scans, key=lambda s: int(s.get("largest_bytes") or 0), default={})
    drives = drives or []
    dsum = lambda k: sum(int(d.get(k) or 0) for d in drives)      # noqa: E731
    return {
        "sharedDrives": [{"name": d.get("name"), "files": int(d.get("file_count") or 0),
                          "bytes": int(d.get("total_bytes") or 0), "members": int(d.get("member_count") or 0),
                          "error": d.get("error")} for d in drives],
        "sharedDriveFiles": dsum("file_count"), "sharedDriveBytes": dsum("total_bytes"),
        "users": len(scans), "files": total("file_count") + total("shortcut_count") + dsum("file_count"),
        "folders": total("folder_count") + dsum("folder_count"),
        "native": total("native_count"), "shortcuts": total("shortcut_count"),
        "bytes": total("total_bytes") + dsum("total_bytes"),
        "largestBytes": int(largest.get("largest_bytes") or 0), "largestOwner": largest.get("source_user"),
        "maxDepth": max((int(s.get("max_depth") or 0) for s in scans), default=0),
        "oversizedNative": total("oversized_native"), "messages": total("messages_total"),
        "threads": total("threads_total"), "labels": total("user_label_count"),
        "events": total("events_total"), "contacts": total("contacts_total"), "tasks": total("tasks_total"),
        "pimScanned": sum(1 for s in scans if s.get("events_total") is not None),
        "estDaysLongestUser": max((float(s.get("est_days") or 0) for s in scans), default=0.0),
        "scannedFrom": min((s["scanned_at"] for s in scans), default=None),
        "scannedTo": max((s["scanned_at"] for s in scans), default=None),
        "types": [{"type": FRIENDLY.get(m, m), "count": n} for m, n in mimes.most_common(15)],
        "handWork": hand,
        "topUsers": [{"user": s["source_user"], "bytes": int(s.get("total_bytes") or 0),
                      "files": int(s.get("file_count") or 0), "messages": int(s.get("messages_total") or 0)}
                     for s in sorted(scans, key=lambda s: -int(s.get("total_bytes") or 0))[:15]],
    }


def _gb(n: int) -> str:
    return f"{n / 1e9:,.1f} GB" if n >= 1e8 else f"{n / 1e6:,.1f} MB"


def render_html(summary: dict, source: str, target: str) -> str:
    e = html.escape
    s = summary
    cards = [("Users", f"{s['users']:,}"), ("Shared drives", f"{len(s.get('sharedDrives') or []):,}"),
             ("Files", f"{s['files']:,}"), ("Folders", f"{s['folders']:,}"),
             ("Google Docs/Sheets/Slides", f"{s['native']:,}"), ("Drive size", _gb(s["bytes"])),
             ("Emails", f"{s['messages']:,}"), ("Conversations", f"{s['threads']:,}"),
             *([("Calendar events", f"{s['events']:,}"), ("Contacts", f"{s['contacts']:,}"),
                ("Tasks", f"{s['tasks']:,}")] if s.get("pimScanned") else []),
             ("Deepest folder", f"{s['maxDepth']} levels")]
    card_html = "".join(f'<div class="card"><div class="v">{e(v)}</div><div class="k">{e(k)}</div></div>' for k, v in cards)
    types = "".join(f"<tr><td>{e(t['type'])}</td><td class=n>{t['count']:,}</td></tr>" for t in s["types"])
    hand = "".join(
        f"<tr><td>{e(label)}</td><td class=n>{h['count']:,}</td><td>{e(h['why'])}</td><td>{len(h['users'])}</td></tr>"
        for label, h in s["handWork"].items())
    drv = "".join(f"<tr><td>{e(str(d['name']))}</td><td class=n>{d['files']:,}</td><td class=n>{_gb(d['bytes'])}</td>"
                  f"<td class=n>{d['members']}</td><td>{e(d['error'] or '')}</td></tr>" for d in s.get("sharedDrives") or [])
    drives_html = (f"<h2>Shared drives</h2><div class=\"wrap\"><table><tr><th>Drive</th><th class=n>Files</th>"
                   f"<th class=n>Size</th><th class=n>Members</th><th>Could not read</th></tr>{drv}</table></div>"
                   if s.get("sharedDrives") else
                   "<h2>Shared drives</h2><p>No shared-drive scan recorded (run discovery for the whole tenant).</p>")
    users = "".join(f"<tr><td>{e(u['user'])}</td><td class=n>{_gb(u['bytes'])}</td><td class=n>{u['files']:,}</td>"
                    f"<td class=n>{u['messages']:,}</td></tr>" for u in s["topUsers"])
    notes = []
    hours = (s.get("estimate") or {}).get("hours") or {}
    if hours.get("total"):
        b = s["estimate"]["basis"]
        t = hours["total"]
        when = "under an hour" if t < 1 else f"about {t:,.0f} hour{'' if round(t) == 1 else 's'}"
        notes.append(f"Estimated time: {when} ({hours['drive']:,.1f} for the files, "
                     f"{hours['mail']:,.1f} for the email), from the speed of this system's own past migrations "
                     f"({b['migrations']}) and email imports ({b['imports']}).")
    if s["largestBytes"]:
        notes.append(f"Largest single file: {_gb(s['largestBytes'])} ({e(str(s['largestOwner']))}). Files of any size "
                     "are copied server-side, without passing through an intermediate server.")
    if s["oversizedNative"]:
        notes.append(f"{s['oversizedNative']:,} Google documents are past Google's 10 MB export limit; they are copied "
                     "server-side, so the limit does not apply.")
    notes.append("Google Photos libraries cannot be migrated by any tool since Google closed them to apps on 31 March "
                 "2025; each person moves theirs with Google Takeout.")
    notes_html = "".join(f"<li>{n}</li>" for n in notes)
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Migration scan</title><style>
:root{{--ink:#1d2433;--muted:#5d6778;--line:#dfe3ea;--bg:#fbfbf8;--accent:#2f6f5e}}
body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,-apple-system,Segoe UI,sans-serif;padding:24px 16px}}
main{{max-width:960px;margin:0 auto}} h1{{font-size:26px;margin:0}} h2{{font-size:17px;margin:28px 0 8px}}
.sub{{color:var(--muted);margin:4px 0 20px}} .cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}}
.card{{border:1px solid var(--line);border-radius:8px;padding:12px;background:#fff}} .v{{font-size:22px;font-weight:600}}
.k{{color:var(--muted);font-size:13px}} table{{width:100%;border-collapse:collapse;background:#fff}}
td,th{{border-bottom:1px solid var(--line);padding:7px 8px;text-align:left;vertical-align:top}} th{{font-size:13px;color:var(--muted)}}
.n{{text-align:right;font-variant-numeric:tabular-nums}} .wrap{{overflow-x:auto}} li{{margin:4px 0}}
@media print{{body{{background:#fff}}}}
</style></head><body><main>
<h1>Migration scan: {e(source)} &rarr; {e(target)}</h1>
<p class="sub">Read-only scan of the source tenant, {e(str(s['scannedFrom'] or '')[:10])}{(' to ' + e(str(s['scannedTo'])[:10])) if s['scannedTo'] != s['scannedFrom'] else ''}. Nothing was changed on either tenant.</p>
<div class="cards">{card_html}</div>
<h2>What only a person can move</h2><div class="wrap"><table><tr><th>Type</th><th class=n>Items</th><th>Why</th><th>Users</th></tr>{hand}</table></div>
<h2>Notes</h2><ul>{notes_html}</ul>
{drives_html}
<h2>Most common file types</h2><div class="wrap"><table><tr><th>Type</th><th class=n>Files</th></tr>{types}</table></div>
<h2>Largest users</h2><div class="wrap"><table><tr><th>User</th><th class=n>Drive</th><th class=n>Files</th><th class=n>Emails</th></tr>{users}</table></div>
</main></body></html>"""


def build(account_id: int, out_dir: str | None = None) -> dict:
    from config import Settings
    s = Settings(account_id=account_id)
    conn = sqlite3.connect(f"file:{s.db_path}?mode=ro", uri=True)
    try:
        scans = latest_scans(conn)
        drives = shared_drives(conn)
    finally:
        conn.close()
    if not scans:
        raise SystemExit("no source scan recorded for this account yet: run discovery first (main.py discover --include-mail)")
    summary = summarise(scans, drives)
    import estimate
    summary["estimate"] = estimate.for_account(account_id, s.db_path)       # the same answer the guided setup shows
    out_dir = out_dir or os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", str(account_id))
    os.makedirs(out_dir, exist_ok=True)
    page = os.path.join(out_dir, "scan-report.html")
    with open(page, "w", encoding="utf-8") as fh:
        fh.write(render_html(summary, s.source_domain or "source", s.target_domain or "target"))
    with open(os.path.join(out_dir, "scan-report.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=1)
    return {"html": page, **{k: summary[k] for k in ("users", "files", "bytes", "messages")}}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account-id", type=int, required=True)
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    print(json.dumps(build(a.account_id, a.out)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
