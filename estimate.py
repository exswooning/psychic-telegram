"""
estimate.py -- how long a migration will take, before it starts: the source scan's size (the discovery table, as
scan_report reads it) at the rates THIS box has measured. Nothing is assumed: with no finished run of a kind on this
box, that part says it has no rate yet (CODE_GUIDE: progress comes from real state, never simulated).

  Drive, and the mail that carries Drive links: the median items an hour of this box's whole migrations (the run
  reports of `migrate` with at least DRIVE_MIN_ITEMS items; a smaller run is mostly start-up), never less than
  Google's daily copy limit allows for the largest Drive (750 GB a day per copier).
  The rest of the mail: the median emails an hour of this box's Google imports (each import's console readings in
  logs/dms/<account>/metrics.history.jsonl: at least IMPORT_MIN_EMAILS over at least an hour).

Split mail runs them one after the other (Drive first, then the import), so the estimate is their sum, before the
checks and catch-ups that follow. Measured on l3novo, 27 Dec 2026: about 40,000 items and 5,000 emails an hour.
Without the old Workspace's administrator there is no import: every email goes through this box, as fast as its line
sends it, and the scan counts emails, not their size. So there the email's time, and the whole, is unknown before a run.

  python estimate.py --account-id 13 [--db path]
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sqlite3
import statistics
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DRIVE_MIN_ITEMS = 10_000
IMPORT_MIN_EMAILS = 10_000
COPY_LIMIT_BYTES_PER_DAY = 750 * 10**9       # Google: per user a day, uploads and copies alike
CACHE_SEC = 3600
_cache: dict = {}


def drive_rates(root: str | None = None) -> list[float]:
    """Items an hour of each whole migration this box has finished."""
    out = []
    for p in glob.glob(os.path.join(root or os.path.join(HERE, "logs", "reports"), "*", "migration-*.json")):
        try:
            with open(p, encoding="utf-8") as fh:
                facts = json.load(fh).get("facts") or {}
        except (OSError, ValueError):
            continue
        run = facts.get("run") or {}
        items, sec = (facts.get("perf") or {}).get("itemsInRun") or 0, run.get("durationSec") or 0
        if (run.get("name") or run.get("job")) == "migrate" and items >= DRIVE_MIN_ITEMS and sec > 0:
            out.append(items / sec * 3600)
    return out


def _readings(path: str) -> list[tuple[float, int]]:
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                n = (r.get("metrics") or {}).get("Emails imported")
                if n is not None and r.get("read_at"):
                    out.append((float(r["read_at"]), int(n)))
    except OSError:
        pass
    return out


def import_rates(root: str | None = None) -> list[float]:
    """Emails an hour of each Google import this box has watched. One import is a run of readings in which
    "Emails imported" never goes down; a new import starts again near zero (dms_migrate.import_eta)."""
    out = []
    for p in glob.glob(os.path.join(root or os.path.join(HERE, "logs", "dms"), "*", "metrics.history.jsonl")):
        run: list[tuple[float, int]] = []
        for t, n in _readings(p) + [(0.0, -1)]:          # the sentinel ends the last import
            if run and n < run[-1][1]:
                span, moved = run[-1][0] - run[0][0], run[-1][1] - run[0][1]
                if span >= 3600 and moved >= IMPORT_MIN_EMAILS:
                    out.append(moved / span * 3600)
                run = []
            run.append((t, n))
    return out


def estimate(scan: dict, drive: list[float], imports: list[float]) -> dict:
    """Hours for Drive, for the import and in all, from a scan ({files, folders, messages, largestBytes})."""
    items, messages = (scan.get("files") or 0) + (scan.get("folders") or 0), scan.get("messages") or 0
    d_rate = statistics.median(drive) if drive else None
    m_rate = statistics.median(imports) if imports else None
    floor = (scan.get("largestBytes") or 0) / COPY_LIMIT_BYTES_PER_DAY * 24
    drive_h = 0.0 if not items else max(items / d_rate, floor) if d_rate else None
    mail_h = 0.0 if not messages else messages / m_rate if m_rate else None
    total = None if drive_h is None or mail_h is None else drive_h + mail_h
    hours = lambda h: None if h is None else round(h, 1)      # noqa: E731
    return {"hours": {"drive": hours(drive_h), "mail": hours(mail_h), "total": hours(total)},
            "basis": {"migrations": len(drive), "itemsPerHour": round(d_rate) if d_rate else None,
                      "imports": len(imports), "emailsPerHour": round(m_rate) if m_rate else None,
                      "copyLimitHours": round(floor, 1)}}


def hours_left(est: dict, landed: dict) -> float | None:
    """What is left of for_account's estimate once `landed` ({files, folders, emails}) is in the new Workspace: each part
    in proportion to its items still to come. None without a scan or a measured rate."""
    scan, hours = est.get("scan") or {}, est.get("hours") or {}
    left = 0.0
    for part, have, of in (("drive", landed["files"] + landed["folders"], (scan.get("files") or 0) + (scan.get("folders") or 0)),
                           ("mail", landed["emails"], scan.get("messages") or 0)):
        if hours.get(part) is None:
            return None
        left += hours[part] * max(0.0, 1 - have / of) if of else 0.0
    return round(left, 1)


def _rates() -> tuple[list[float], list[float]]:
    if not _cache or time.time() - _cache["at"] > CACHE_SEC:
        _cache.update(at=time.time(), rates=(drive_rates(), import_rates()))
    return _cache["rates"]


def for_account(account_id: int, db_path: str | None) -> dict:
    """The account's newest source scan and how long migrating it would take; {"scan": None} before any scan."""
    import scan_report
    from config import Settings
    if not db_path or not os.path.isfile(db_path):
        return {"accountId": account_id, "scan": None}
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    try:
        scans, drives = scan_report.latest_scans(conn), scan_report.shared_drives(conn)
    finally:
        conn.close()
    if not scans:
        return {"accountId": account_id, "scan": None}
    s = scan_report.summarise(scans, drives)
    scan = {k: s[k] for k in ("users", "files", "folders", "bytes", "messages", "scannedTo")}
    # The largest Drive one copier moves: a person's own, or a shared drive (copied by its members in turn).
    scan["largestBytes"] = max([u["bytes"] for u in s["topUsers"]] + [d["bytes"] for d in s["sharedDrives"]] + [0])
    drive, imports = _rates()
    if Settings(account_id=account_id).source_auth == "user":
        imports = []        # no import without the old Workspace's administrator: its speed says nothing about this email
    return {"accountId": account_id, "scan": scan, **estimate(scan, drive, imports)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--account-id", type=int, required=True)
    ap.add_argument("--db", help="the ledger (default: the account's own)")
    a = ap.parse_args(argv)
    if not a.db:
        from config import Settings
        a.db = Settings(account_id=a.account_id).db_path
    print(json.dumps(for_account(a.account_id, a.db), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
