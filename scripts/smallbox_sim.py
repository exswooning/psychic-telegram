"""
One simulated migration on Bitport's own fake Google services, for sizing a small box.

The real Drive and mail engines run against tests/fakes.py, each call delayed by --latency
(Google answers in ~50-200 ms), so the process spends its time the way a real one does: waiting.
Prints one JSON line: users, items moved, seconds, peak memory. Run several at once inside a
memory/CPU-limited cgroup to see how many migrations a box holds.

    python3 scripts/smallbox_sim.py --users 5 --files 40 --messages 60 --latency 0.1
"""
from __future__ import annotations

import argparse
import json
import os
import resource
import sys
import tempfile
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "tests")]

import drive_engine  # noqa: E402
import fakes  # noqa: E402
import gmail_engine  # noqa: E402
from config import Settings  # noqa: E402
from db import MigrationDB, bulk_seed_identities  # noqa: E402
from resilience import DailyQuotaGuard  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--users", type=int, default=5)
    ap.add_argument("--files", type=int, default=40)
    ap.add_argument("--messages", type=int, default=60)
    ap.add_argument("--latency", type=float, default=0.1)
    a = ap.parse_args(argv)

    # Google's latency on every call, and a bounded call log (the fakes keep every call for tests).
    real_exec, real_init = fakes._Call.execute, fakes.FakeService.__init__
    fakes._Call.execute = lambda self, num_retries=0: (time.sleep(a.latency), real_exec(self, num_retries))[1]

    def init(self, owner, tenant):
        real_init(self, owner, tenant)
        self.calls = deque(maxlen=200)
    fakes.FakeService.__init__ = init
    drive_engine.MediaFileUpload, drive_engine.MediaIoBaseDownload = fakes.FakeMediaUpload, fakes.FakeDownloader
    gmail_engine.MediaFileUpload, gmail_engine.MediaIoBaseUpload = fakes.FakeMediaUpload, fakes.FakeIoUpload

    tmp = tempfile.mkdtemp(prefix="smallbox-")
    s = Settings()
    s.db_path, s.scratch_dir = os.path.join(tmp, "migration.db"), os.path.join(tmp, "scratch")
    s.source_domain, s.target_domain = "tenanta.com", "tenantb.com"
    s.transfer_mode, s.dry_run, s.owned_only = "server_side", False, True
    s.per_user_qps = s.drive_write_qps = 10_000.0      # pacing is modelled by --latency instead
    s.rewrite_drive_links = s.verify_on_complete = s.first_pass_acceptance = False
    s.migration_checks_enabled = s.auto_repair_on_verification = s.auto_provision_users = False
    s.mtime_settle_sec = 0
    os.makedirs(s.scratch_dir, exist_ok=True)

    db = MigrationDB(s.db_path)
    pairs = [(f"u{i}@tenanta.com", f"u{i}@tenantb.com") for i in range(a.users)]
    bulk_seed_identities(db, pairs)
    auth = fakes.FakeAuth(s)
    for src, _ in pairs:
        d, g = auth.source_drive(src), auth.source_gmail(src)
        for i in range(a.files):
            d.add_binary(f"f{i}.pdf", data=b"x" * 2048)
        for i in range(a.messages):
            g.add_message(f"From: x@ext.com\r\nTo: {src}\r\nSubject: m{i}\r\n\r\nbody {i}\r\n".encode())

    def one(pair):
        src, tgt = pair
        drive_engine.DriveMigrator(auth, db, s, src, tgt, DailyQuotaGuard(db, tgt, s.effective_upload_cap())).run()
        gmail_engine.GmailMigrator(auth, db, s, src, tgt).run()

    t0 = time.monotonic()
    with ThreadPoolExecutor(max(1, s.user_workers)) as pool:
        list(pool.map(one, pairs))
    moved = sum(len(auth.target_drive(t).store) - 1 + len(auth.target_gmail(t).messages) for _, t in pairs)
    print(json.dumps({"users": a.users, "moved": moved, "expected": a.users * (a.files + a.messages),
                      "seconds": round(time.monotonic() - t0, 1), "user_workers": s.user_workers,
                      "peak_mb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
