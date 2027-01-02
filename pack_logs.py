"""
Gzip old logs and reports, so a small disk holds many finished migrations.

A finished client's logs/ outweighs its ledger (l3novo, 22 Dec 2026: 9.8 GB of logs beside 14 GB of
data) and text compresses about tenfold. Files untouched for --days are gzipped in place (name.gz);
"latest" files, anything already compressed, and the incident feed are left alone, since pages and
watchers read those. Ledgers are not touched: a Delta, the Mirror and teardown still need them.

    python3 pack_logs.py              # pack logs/ older than 30 days
    python3 pack_logs.py --days 7 --dry-run
"""
from __future__ import annotations

import argparse
import gzip
import os
import shutil
import time

SUFFIXES = (".log", ".json", ".jsonl", ".txt", ".out", ".csv", ".md")


def candidates(root: str, days: float, now: float | None = None):
    cutoff = (now or time.time()) - days * 86400
    for d, _, files in os.walk(root):
        if os.path.basename(d) == "incidents":
            continue
        for f in files:
            p = os.path.join(d, f)
            if not f.endswith(SUFFIXES) or "latest" in f:
                continue
            try:
                if os.path.getmtime(p) < cutoff:
                    yield p
            except OSError:
                pass


def pack(path: str) -> int:
    """Gzip one file in place, keeping its time; returns bytes saved."""
    st = os.stat(path)
    with open(path, "rb") as src, gzip.open(path + ".gz", "wb", compresslevel=6) as dst:
        shutil.copyfileobj(src, dst)
    os.utime(path + ".gz", (st.st_atime, st.st_mtime))
    os.remove(path)
    return st.st_size - os.path.getsize(path + ".gz")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default="logs")
    ap.add_argument("--days", type=float, default=float(os.getenv("PACK_LOGS_DAYS", "30")))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    n = saved = 0
    for p in candidates(a.root, a.days):
        n += 1
        if not a.dry_run:
            saved += pack(p)
    print(f"{'would pack' if a.dry_run else 'packed'} {n} file(s), saved {saved / 1e6:.0f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
