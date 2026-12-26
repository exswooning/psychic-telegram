"""How fast is this machine's line, and is download-and-upload worth it here?

    python scripts/ops/speed_check.py                  # internet download and upload, 3 connections each
    python scripts/ops/speed_check.py --account-id 5   # plus Google Drive's download speed through that account's source key

Bytes through this host are what download-and-upload moves; a server-side copy moves none. Measured on l3novo (Nepal Telecom, 6 Dec
2026): internet 6 MB/s down, 13 MB/s up, but Drive only 1.1-1.6 MB/s down -- the route to Google, not the plan, is the limit.
Download-and-upload pays off at about DRIVE_WORTH_IT_MBPS of Drive download. Read-only: the Drive test reads 16 MiB ranges.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import os
import sys
import time
import urllib.request

DRIVE_WORTH_IT_MBPS = 5.0
DOWN_URL = "https://speed.cloudflare.com/__down?bytes=50000000"
UP_URL = "https://speed.cloudflare.com/__up"
CHUNK = 16 * 2 ** 20


def mb_per_s(nbytes: int, seconds: float) -> float:
    return nbytes / 1e6 / seconds if seconds > 0 else 0.0


def verdict(drive_mb_s: float | None) -> str:
    if drive_mb_s is None:
        return "Drive speed not measured: run with --account-id to know whether download-and-upload is worth it here."
    if drive_mb_s >= DRIVE_WORTH_IT_MBPS:
        return (f"Drive downloads at {drive_mb_s:.1f} MB/s: download-and-upload can add real throughput beside a server-side "
                "copy (about 85 GB a day per MB/s).")
    return (f"Drive downloads at {drive_mb_s:.1f} MB/s, under {DRIVE_WORTH_IT_MBPS:.0f}: download-and-upload would add under "
            f"{drive_mb_s * 86400 / 1000:.0f} GB a day. Not worth it here; keep to server-side copies.")


def _down(_=None) -> tuple[int, float]:
    t = time.time()
    n = len(urllib.request.urlopen(DOWN_URL, timeout=60).read())
    return n, time.time() - t


def _up(_=None) -> tuple[int, float]:
    data = os.urandom(25_000_000)
    t = time.time()
    urllib.request.urlopen(urllib.request.Request(UP_URL, data=data, method="POST"), timeout=90).read()
    return len(data), time.time() - t


def parallel(fn, n: int = 3) -> float:
    """Combined MB/s of n simultaneous transfers (their bytes over the slowest one's time)."""
    with cf.ThreadPoolExecutor(n) as pool:
        got = list(pool.map(fn, range(n)))
    return mb_per_s(sum(b for b, _ in got), max(s for _, s in got))


def drive_download(account_id: int, parts: int = 4) -> float:
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
    from auth import AuthManager
    from config import Settings
    st = Settings(account_id=account_id)
    a = AuthManager(st)
    user = next(r[0] for r in __import__("sqlite3").connect(f"file:{st.db_path}?mode=ro", uri=True).execute(
        "SELECT source_email FROM identity_map WHERE entity_type='user' ORDER BY source_email"))
    f = a.source_drive(user).files().list(q="'me' in owners and mimeType != 'application/vnd.google-apps.folder'",
                                          orderBy="quotaBytesUsed desc", pageSize=1, fields="files(id,size)").execute()["files"][0]

    def part(i):
        req = a.source_drive(user).files().get_media(fileId=f["id"])
        req.headers["Range"] = f"bytes={i * CHUNK}-{(i + 1) * CHUNK - 1}"
        t = time.time()
        return len(req.execute()), time.time() - t
    return parallel(part, parts)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account-id", type=int, help="also time Drive downloads through this account's source key")
    args = ap.parse_args(argv)
    print(f"internet download: {parallel(_down):.1f} MB/s")
    print(f"internet upload:   {parallel(_up):.1f} MB/s")
    drive = drive_download(args.account_id) if args.account_id else None
    if drive is not None:
        print(f"Drive download:    {drive:.2f} MB/s")
    print(verdict(drive))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
