"""chaos_run.py -- break things on purpose while a migration of a DECLARED-SANDBOX pair runs, and log what was done.

fableplan2 P5.5 (operator, 7 Dec 2026: "the next run of the migration fuck with everything and see if bitport handles
it"). Started beside a running migrate job, on the box, so it outlives any SSH session:

    systemd-run --unit=bitport-chaos /opt/bitport/.venv/bin/python scripts/ops/chaos_run.py --account-id 5

Each fault waits for its pass (the run's own `PASS i/n` markers), undoes itself (a network cut and a disk fill also
have a systemd timer that undoes them if this process dies), and is logged with what Bitport should do about it, to
logs/chaos/<account>/<time>.jsonl -- read afterwards against the run's log, incidents and ledger. Refused unless both
domains are declared sandboxes and neither is a government domain. Not done: running the box out of memory (the OOM
killer could take sshd or tailscaled and the box with them), and the reboot (done by a person, once, by hand).
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import random
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from types import SimpleNamespace

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, HERE)
PY = os.path.join(HERE, ".venv", "bin", "python")
FILL = os.path.join(HERE, "chaos-disk.fill")
LOG = None


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def say(fault: str, did: str, expect: str = "", **more) -> None:
    line = json.dumps({"at": now(), "fault": fault, "did": did, "expect": expect, **more}, ensure_ascii=False)
    print(line, flush=True)
    if LOG:
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def refuse_reason(settings) -> str | None:
    import domain_guard
    for d in (settings.source_domain, settings.target_domain):
        if domain_guard.is_government(d):
            return f"{d} is a government domain"
        why = domain_guard.refuse_reason(d, "Chaos")
        if why:
            return why
    return None


def run_log(aid: int, since: float) -> str | None:
    logs = [p for p in glob.glob(os.path.join(HERE, "logs", "jobs", str(aid), "runs", "migrate.*.log"))
            if os.path.getmtime(p) >= since - 120]
    return max(logs, key=os.path.getmtime) if logs else None


def run_pid(log: str) -> int | None:
    m = re.search(r"PASS \d+/\d+ pid=(\d+)", open(log, encoding="utf-8", errors="replace").read())
    return int(m.group(1)) if m else None


def alive(pid: int | None) -> bool:
    try:
        os.kill(pid, 0)
        return bool(pid)
    except (OSError, TypeError):
        return False


def wait_pass(log: str, n: int, timeout: float) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        text = open(log, encoding="utf-8", errors="replace").read()
        if re.search(rf"PASS {n}/\d+ pid=", text):
            return True
        pid = run_pid(log)      # None until the first PASS marker: not yet known is not dead
        if "=== run finished" in text or (pid and not alive(pid)):
            return False
        time.sleep(15)
    return False


def nap(sec: float, pid: int) -> bool:
    """Sleep, but say False the moment the run is gone."""
    end = time.time() + sec
    while time.time() < end:
        if not alive(pid):
            return False
        time.sleep(min(10, end - time.time()))
    return True


# ---- the faults ---------------------------------------------------------------------------------------------------

def kill_one_shard(aid: int) -> None:
    out = subprocess.run(["pgrep", "-f", f"main.py --account-id {aid} run-shard"], capture_output=True, text=True).stdout.split()
    if not out:
        return say("shard_kill", "no shard running: skipped")
    pid = int(random.choice(out))
    os.kill(pid, signal.SIGKILL)
    say("shard_kill", f"SIGKILL one of {len(out)} shard processes (pid {pid})",
        "the parent notices the shard died; its users are retried or left resumable, the run goes on")


def hold_ledger(db_path: str, sec: float = 45) -> None:
    c = sqlite3.connect(db_path, timeout=60, isolation_level=None)
    c.execute("BEGIN IMMEDIATE")
    say("ledger_lock", f"held the ledger's write lock for {sec:.0f}s", "writers wait (busy timeout 120s); no item fails")
    try:
        time.sleep(sec)
    finally:
        c.execute("ROLLBACK")
        c.close()


def source_chaos(aid: int, minutes: float) -> subprocess.Popen:
    path = os.path.join(HERE, "logs", "delta", str(aid), f"manifest-chaos-{datetime.now(timezone.utc):%m%d%H%M}.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)      # the first run on an account has no logs/delta/<id> yet
    p = subprocess.Popen([PY, "delta_mutate.py", "--account-id", str(aid), "chaos", "--minutes", str(minutes),
                          "--users", "30", "--manifest", path], cwd=HERE,
                         stdout=open(path.replace(".json", ".log"), "w"), stderr=subprocess.STDOUT)
    say("source_edits", f"delta_mutate chaos for {minutes:.0f} min on 30 source users (pid {p.pid})",
        "the run goes on; a change after a user's walk lands in the next delta", manifest=path)
    return p


def target_interference(aid: int, user: str) -> None:
    import campaign_changes as cc
    from auth import AuthManager
    from config import Settings
    from db import MigrationDB
    st = Settings(account_id=aid)
    db = MigrationDB(st.db_path)
    ctx = SimpleNamespace(auth=AuthManager(st), db=db, settings=st, src=user, tgt=db.resolve_identity(user) or user)
    for name, fn, expect in (("target_delete", cc.missing_on_target, "verify finds it missing; repair copies it again"),
                             ("target_grant_removed", cc.grant_missing, "verify finds the grant missing; repair grants it")):
        try:
            say(name, fn(ctx), expect, user=user)
        except Exception as exc:      # noqa: BLE001 - one fault not made is logged, never stops the rest
            say(name, f"not made: {str(exc)[:200]}", user=user)


def restart_units() -> None:
    subprocess.run(["systemctl", "restart", "bitport-api", "bitport-webui"], check=False, timeout=300)
    say("units_restart", "restarted bitport-api and bitport-webui", "the run (its own process) goes on")


def _iface() -> str:
    out = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True).stdout.split()
    return out[out.index("dev") + 1]


def network_cut(sec: int = 180) -> None:
    rule = ["OUTPUT", "-o", _iface(), "-p", "tcp", "--dport", "443", "-j", "DROP"]
    subprocess.run(["systemd-run", f"--on-active={sec + 60}", "--unit=bitport-chaos-net-undo", "iptables", "-D", *rule], check=False)
    subprocess.run(["iptables", "-I", *rule], check=True)
    say("network_cut", f"dropped every outgoing HTTPS packet on {rule[2]} for {sec}s (Tailscale's own UDP untouched)",
        "every Google call retries; a network-down failure is named and repaired, nothing is lost")
    try:
        time.sleep(sec)
    finally:
        subprocess.run(["iptables", "-D", *rule], check=False)
        say("network_cut", "outgoing HTTPS restored")


def disk_fill(pct: float = 0.91, sec: int = 240) -> None:
    total, used, _ = shutil.disk_usage(HERE)
    need = int(total * pct) - used
    if need <= 0:
        return say("disk_fill", "already above the mark: skipped")
    subprocess.run(["systemd-run", f"--on-active={sec + 120}", "--unit=bitport-chaos-disk-undo", "rm", "-f", FILL], check=False)
    subprocess.run(["fallocate", "-l", str(need), FILL], check=True)
    say("disk_fill", f"filled the disk to {pct:.0%} ({need / 2**30:.1f} GiB) for {sec}s",
        "housekeeping trims and an incident opens at 90%; ledger writes still succeed; the run goes on")
    try:
        time.sleep(sec)
    finally:
        try:
            os.remove(FILL)
        except OSError:
            pass
        say("disk_fill", "fill removed")


def suspend_target(aid: int, user: str, suspended: bool) -> None:
    import campaign_changes as cc
    from auth import AuthManager
    from config import Settings
    from db import MigrationDB
    st = Settings(account_id=aid)
    db = MigrationDB(st.db_path)
    ctx = SimpleNamespace(auth=AuthManager(st), db=db, settings=st, src=user, tgt=db.resolve_identity(user) or user)
    say("dms_held" if suspended else "dms_held_release", cc.suspend(ctx, suspended),
        "that user's pass fails; the DMS holds them (dms_not_started / dms_user_held) and starts for the rest"
        if suspended else "rerun this user from the UI: they finish, the DMS takes them, the incident closes", user=user)


def cleanup() -> None:
    try:
        subprocess.run(["iptables", "-D", "OUTPUT", "-o", _iface(), "-p", "tcp", "--dport", "443", "-j", "DROP"],
                       check=False, capture_output=True)
    except Exception:      # noqa: BLE001
        pass
    try:
        os.remove(FILL)
    except OSError:
        pass


def main(argv=None) -> int:
    global LOG
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account-id", type=int, required=True)
    ap.add_argument("--interfere-user", default=None, help="source user whose target copy is tampered with")
    ap.add_argument("--hold-user", default=None, help="source user suspended on the target for F-dms-held")
    args = ap.parse_args(argv)
    from config import Settings
    st = Settings(account_id=args.account_id)
    why = refuse_reason(st)
    if why:
        print(f"REFUSED: {why}")
        return 2
    os.makedirs(os.path.join(HERE, "logs", "chaos", str(args.account_id)), exist_ok=True)
    LOG = os.path.join(HERE, "logs", "chaos", str(args.account_id), f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.jsonl")
    start = time.time()
    interfere = args.interfere_user or f"p100@{st.source_domain}"
    hold = args.hold_user or f"t19@{st.source_domain}"
    signal.signal(signal.SIGTERM, lambda *a: (cleanup(), sys.exit(1)))
    try:
        log = None
        while not log and time.time() - start < 600:
            log = run_log(args.account_id, start)
            time.sleep(5)
        if not log or not wait_pass(log, 1, 3600):
            say("start", "no running migrate with a first pass: nothing done")
            return 1
        pid = run_pid(log)
        say("start", f"watching {os.path.basename(log)} (pid {pid})")
        chaos = None
        if nap(180, pid):
            kill_one_shard(args.account_id)
        if nap(120, pid):
            hold_ledger(st.db_path)
        if nap(30, pid):
            chaos = source_chaos(args.account_id, 15)
        if nap(120, pid):
            target_interference(args.account_id, interfere)
        if wait_pass(log, 2, 6 * 3600):
            if nap(120, pid):
                restart_units()
            if nap(180, pid):
                network_cut()
            if nap(300, pid):
                disk_fill()
        if wait_pass(log, 3, 6 * 3600) and nap(30, pid):
            suspend_target(args.account_id, hold, True)
        while alive(pid):
            time.sleep(30)
        say("end", "the run has ended", "read its report, the incidents and the ledger against this log")
        if chaos and chaos.poll() is None:
            chaos.terminate()
        return 0
    finally:
        cleanup()


if __name__ == "__main__":
    sys.exit(main())
