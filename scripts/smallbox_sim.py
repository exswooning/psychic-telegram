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
import itertools
import logging
import json
import os
import random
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
    ap.add_argument("--fault-rate", type=float, default=0.0,
                    help="share of calls that fail: 429/403 rate limits, 500/503, timeouts, resets")
    ap.add_argument("--lost-reply-rate", type=float, default=0.0,
                    help="share of calls that DO the write, then time out (the reply is lost)")
    ap.add_argument("--crash-after", type=int, default=0,
                    help="kill the run after N calls, then resume on the same ledger")
    ap.add_argument("--db-dir", default="", help="where the ledger goes (e.g. a tiny disk)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--pass-gap", type=float, default=0.0, help="seconds between a failed pass and the next")
    a = ap.parse_args(argv)
    logging.basicConfig(level=os.getenv("SIM_LOG", "WARNING"), format="%(relativeCreated)d %(threadName)s %(message)s")

    # Google's latency on every call, faults, and a bounded call log (the fakes keep every call).
    real_exec, real_init = fakes._Call.execute, fakes.FakeService.__init__
    rnd, lock, n_calls, dead = random.Random(a.seed), __import__("threading").Lock(), itertools.count(1), [False]
    faults = [lambda: fakes.http_error(429, "rateLimitExceeded"), lambda: fakes.http_error(403, "userRateLimitExceeded"),
              lambda: fakes.http_error(500, "backendError"), lambda: fakes.http_error(503, "backendError"),
              lambda: TimeoutError("The read operation timed out"), lambda: ConnectionResetError(104, "reset by peer")]
    stats = {"faults": 0, "lost_replies": 0, "crashes": 0}

    def execute(self, num_retries=0):
        time.sleep(a.latency)
        with lock:
            n, r = next(n_calls), rnd.random()
            if a.crash_after and n == a.crash_after:
                dead[0] = True
                stats["crashes"] += 1
            if dead[0]:
                raise fakes.FakeProcessKilled("killed")
            fault = rnd.choice(faults) if r < a.fault_rate else None
            lost = not fault and r < a.fault_rate + a.lost_reply_rate
            stats["faults" if fault else "lost_replies"] += 1 if (fault or lost) else 0
        if fault:
            raise fault()
        out = real_exec(self, num_retries)
        if lost:
            raise TimeoutError("The read operation timed out")
        return out
    fakes._Call.execute = execute

    def init(self, owner, tenant):
        real_init(self, owner, tenant)
        self.calls = deque(maxlen=200)
    fakes.FakeService.__init__ = init
    drive_engine.MediaFileUpload, drive_engine.MediaIoBaseDownload = fakes.FakeMediaUpload, fakes.FakeDownloader
    gmail_engine.MediaFileUpload, gmail_engine.MediaIoBaseUpload = fakes.FakeMediaUpload, fakes.FakeIoUpload

    tmp = tempfile.mkdtemp(prefix="smallbox-", dir=a.db_dir or None)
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
            g.add_message(f"From: x@ext.com\r\nTo: {src}\r\nMessage-ID: <m{i}.{src}>\r\nSubject: m{i}\r\n\r\nbody {i}\r\n".encode())

    def one(pair):
        src, tgt = pair
        drive_engine.DriveMigrator(auth, db, s, src, tgt, DailyQuotaGuard(db, tgt, s.effective_upload_cap())).run()
        gmail_engine.GmailMigrator(auth, db, s, src, tgt).run()

    t0, errors = time.monotonic(), []
    def landed():
        return sum(len(auth.target_drive(t).store) - 1 + len(auth.target_gmail(t).messages) for _, t in pairs)
    passes = 0
    for passes in range(1, 4):          # a crash is resumed, and a short pass gets a follow-on, on the same ledger
        try:
            with ThreadPoolExecutor(max(1, s.user_workers)) as pool:
                list(pool.map(one, pairs))
        except BaseException as e:      # noqa: BLE001 -- FakeProcessKilled is a BaseException
            errors.append(f"{type(e).__name__}: {str(e)[:120]}")
            dead[0] = False
            time.sleep(a.pass_gap)
            db = MigrationDB(s.db_path)  # a fresh process opens the ledger again
            continue
        if landed() >= a.users * (a.files + a.messages):
            break
        time.sleep(a.pass_gap)
    drive = sum(len(auth.target_drive(t).store) - 1 for _, t in pairs)
    mail = sum(len(auth.target_gmail(t).messages) for _, t in pairs)
    def dupes(names):
        return len(names) - len(set(names))
    from collections import Counter
    dup_detail = [(t, n, c, [(f["id"], f.get("parents"), f.get("trashed")) for f in auth.target_drive(t).store.values() if f.get("name") == n])
                  for _, t in pairs for n, c in Counter(f.get("name") for f in auth.target_drive(t).store.values()
                                                        if str(f.get("name", "")).endswith(".pdf")).items() if c > 1]
    if dup_detail:
        print("DUPLICATES", dup_detail[:5], file=sys.stderr)
    dup_files = sum(dupes([f.get("name") for f in auth.target_drive(t).store.values() if str(f.get("name", "")).endswith(".pdf")]) for _, t in pairs)
    dup_mail = sum(dupes([m.get("raw", "") for m in auth.target_gmail(t).messages.values()]) for _, t in pairs)
    expected = a.users * (a.files + a.messages)
    print(json.dumps({"users": a.users, "moved": drive + mail, "expected": expected,
                      "drive": drive, "mail": mail, "duplicate_files": dup_files, "duplicate_mail": dup_mail,
                      "ok": drive + mail == expected, "passes": passes, "ledger": s.db_path, "errors": errors[:3], **stats,
                      "seconds": round(time.monotonic() - t0, 1), "user_workers": s.user_workers,
                      "peak_mb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // (1 << (20 if sys.platform == "darwin" else 10))}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
