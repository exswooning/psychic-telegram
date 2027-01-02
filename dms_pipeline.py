#!/usr/bin/env python3
"""The DMS after a split run, end to end -- the `dms` job api_server._start_dms launches.

1. decide who it may take (dms_handoff.assess) and RECORD it before anything starts:
   logs/dms/<account>/decision.json; a held user also opens an incident (dms_user_held) with its reason;
2. import for every ready user (dms_migrate.py --apply ... with an identity file of the ready users only);
3. CONFIRM the import started: this launch's own output must read "import status:" within
   DMS_START_CONFIRM_MIN (30) minutes -- a wait for the source admin's approval extends the window
   while it lasts. Never assumed, never read from an earlier run. Otherwise: stopped, incident;
4. delta: re-run the import (same map, no fresh import) while the console still reports failed emails,
   at most DMS_DELTA_ATTEMPTS (5) times, stopping with an incident when the count stops falling;
5. align the labels of delivered mail whose content the reconciliation proved (dms_label_alignment:
   no body is read; DMS_ALIGN_LABELS=0 switches it off).
Exit 0 once the import is finished -- zero failed, or a remainder a delta no longer lowers (an incident
names it) -- and api_server then starts the full verify with repair. An unknown result is never a finish.

    python dms_pipeline.py --account-id 3 --identities logs/dms/3/identities-45u-ab12.csv \
        [--watch 720 --until-done 4320 --timeout 200 --source-domain ... --target-admin ... --source-admin ...]
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import sqlite3
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
CONFIRMED = "import status:"
REMAINDER = 4      # the import finished and a delta no longer lowers its failed count: named, not unknown
# "DMS reconciliation:" is the delivery check reading mailboxes (the stale-map path before an import): progress, not silence.
STILL_WAITING = ("waiting for the source admin to approve", "another import is driving the console",
                 "DMS reconciliation:")


HELD_PREFIX = "held users: "


def _incident(**kw) -> None:
    try:
        import run_watch
        run_watch.open_incident(**kw)
    except Exception as exc:      # noqa: BLE001 - the decision stands even if it cannot be recorded
        print(f"could not record an incident: {exc}", flush=True)


def _users(path: str) -> set[str]:
    rows = [l.split(",")[0].strip().lower() for l in open(path, encoding="utf-8").read().splitlines() if l.strip()]
    return {r for r in rows if r and r != "source_email"}


def console_map(out_dir: str, ready_path: str, held: dict) -> str | None:
    """The map the console already holds, when a delta on it is right: it covers every ready user and holds no
    held one. A delta's ready list shrinks as users finish, so a new name every time read as a stale map
    (a. -> b., 18 Nov 2026); only a map that LACKS users, or carries one held back, is stale."""
    import dms_migrate
    try:
        with open(os.path.join(out_dir, dms_migrate.CONSOLE_MAP_MARK), encoding="utf-8") as fh:
            path = fh.read().strip()
        on_console = _users(path)
    except OSError:
        return None
    if _users(ready_path) <= on_console and not ({u.lower() for u in held} & on_console):
        return path
    return None


def named_by_content(path: str, n: int) -> str:
    """The ready list renamed `identities-ready-<n>u-<hash>.csv`. dms_migrate knows a map already on the
    console as its own by the file's NAME; one fixed name made another run's map read as this one's, and a
    delta re-ran those users (a. -> b., 18 Nov 2026: the 11-user pilot map, 0 imported). A different user
    set is now a different name, which dms_migrate reports as a stale map instead of re-running it."""
    import hashlib
    with open(path, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()[:8]
    named = os.path.join(os.path.dirname(path), f"identities-ready-{n}u-{digest}.csv")
    os.replace(path, named)
    return named


def ready_identities(path: str, held: dict[str, str], out_path: str) -> int:
    """Copy the identity file without the held users; returns how many users it keeps."""
    lines = [l for l in open(path, encoding="utf-8").read().splitlines() if l.strip()]
    header = lines[0] if lines and lines[0].lower().startswith("source_email") else None
    rows = [l for l in (lines[1:] if header else lines) if l.split(",")[0].strip().lower() not in held]
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(([header] if header else []) + rows) + "\n")
    return len(rows)


def run_confirmed(argv: list[str], confirm_sec: float, *, env=None, cwd=HERE) -> int:
    """Run the import, streaming its output; stop it unless it reports an import status in time.
    0 = it ran to its end after confirming; 3 = never confirmed (stopped); otherwise its own exit code."""
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            env=env, cwd=cwd, bufsize=1)
    lines: queue.Queue = queue.Queue()
    threading.Thread(target=lambda: [lines.put(l) for l in proc.stdout] and None, daemon=True).start()
    deadline, confirmed = time.monotonic() + confirm_sec, False
    while True:
        try:
            line = lines.get(timeout=0.5)
            print(line, end="", flush=True)
            if CONFIRMED in line:
                confirmed = True
            elif any(w in line for w in STILL_WAITING):
                deadline = time.monotonic() + confirm_sec      # a person or another import is the wait
        except queue.Empty:
            if proc.poll() is not None and lines.empty():
                break
        if not confirmed and time.monotonic() > deadline and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                proc.kill()
            return 3
    rc = proc.wait()
    return 3 if not confirmed and rc == 0 else rc


def failed_count(metrics_path: str) -> tuple[int, str]:
    try:
        m = json.load(open(metrics_path))
        return int((m.get("metrics") or {}).get("Emails failed", -1)), str(m.get("status", "?"))
    except Exception:      # noqa: BLE001 - unknown is not zero
        return -1, "?"


def _remainder_path(metrics_path: str) -> str:
    return os.path.join(os.path.dirname(metrics_path) or ".", "dms-remainder.json")


def _remainder(metrics_path: str, n: int | None = None) -> int | None:
    """The failed count the last run gave up on (Google will not import those). `n` records one."""
    p = _remainder_path(metrics_path)
    if n is not None:
        with open(p, "w") as fh:
            json.dump({"failed": n}, fh)
        return n
    try:
        return int(json.load(open(p))["failed"])
    except Exception:      # noqa: BLE001 - no record: retry as before
        return None


def delta_until_zero(run, metrics_path: str, attempts: int, account_id) -> int:
    """`run()` runs one delta import and returns its exit code.

    A delta is a whole import again (~1 h on a. -> b.) plus the whole count check, so the same few emails Google
    has refused on every run since are not retried: when the first count equals the remainder the last run left,
    it stops at once (a. -> b., 14 Dec 2026: 2 failed emails cost ~2.5 h per catch-up)."""
    prev = None
    for attempt in range(1, attempts + 1):
        n, status = failed_count(metrics_path)
        print(f"dms: after attempt {attempt - 1}: status={status} failed={n}", flush=True)
        if n == 0 and status.lower().startswith("complete"):
            print("dms: DONE -- the DMS reports zero failed emails", flush=True)
            _remainder(metrics_path, 0)
            return 0
        if attempt == 1 and n > 0 and status.lower().startswith("complete") and _remainder(metrics_path) == n:
            print(f"dms: the same {n} failed email(s) the last run left (Google will not import them); no delta", flush=True)
            return REMAINDER
        if n < 0 or not status.lower().startswith("complete"):
            _incident(kind="dms_not_started", title="The DMS result could not be read",
                      summary=f"status={status} failed={n}; no further delta started for account {account_id}",
                      account_id=account_id, job_name="dms", fingerprint=f"dms_unknown:{account_id}", severity="warn")
            return 2
        if prev is not None and n >= prev:
            _incident(kind="dms_not_started", title="The DMS delta is not reducing failures",
                      summary=f"{prev} -> {n} failed emails after {attempt - 1} delta(s) for account {account_id}",
                      account_id=account_id, job_name="dms", fingerprint=f"dms_stuck:{account_id}", severity="warn")
            _remainder(metrics_path, n)
            return REMAINDER
        prev = n
        print(f"dms: delta attempt {attempt} for {n} failed email(s)", flush=True)
        run()
    n, status = failed_count(metrics_path)
    if n == 0 and status.lower().startswith("complete"):
        return 0
    _incident(kind="dms_not_started", title="The DMS still has failed emails",
              summary=f"{n} failed after {attempts} deltas for account {account_id}", account_id=account_id,
              job_name="dms", fingerprint=f"dms_stuck:{account_id}", severity="warn")
    if status.lower().startswith("complete"):
        _remainder(metrics_path, n)
        return REMAINDER
    return 2


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account-id", type=int, required=True)
    ap.add_argument("--identities", required=True)
    ap.add_argument("--check-only", action="store_true",
                    help="no import: check what the last import delivered (dms_migrate --reconcile-only), then labels")
    ap.add_argument("--link-mail-later", action="store_true",
                    help="the DMS carries all mail now, link mail unrewritten; dms_link_rewrite.py repairs it after Drive")
    ap.add_argument("--only-users", default="", help="comma-separated source users: a pilot (the rest are left out of the map)")
    args, passthrough = ap.parse_known_args(argv)
    from auth import AuthManager
    from config import Settings
    import dms_handoff
    import dms_migrate
    st = Settings(account_id=args.account_id)
    out_dir = os.path.join(HERE, "logs", "dms", str(args.account_id))
    os.makedirs(out_dir, exist_ok=True)

    if args.only_users:
        wanted = {u.strip().lower() for u in args.only_users.split(",") if u.strip()}
        with open(args.identities, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        header = lines[0].lower().startswith("source")
        keep = [l for l in (lines[1:] if header else lines) if l.split(",")[0].strip().lower() in wanted]
        args.identities = os.path.join(out_dir, "identities-only.csv")
        with open(args.identities, "w", encoding="utf-8") as fh:
            fh.write("\n".join(([lines[0]] if header else []) + keep) + "\n")
        print(f"dms: ONLY {len(keep)} of {len(wanted)} named user(s) are in the map", flush=True)
    auth = AuthManager(st)
    with sqlite3.connect(f"file:{st.db_path}?mode=ro", uri=True) as conn:
        held, notes = dms_handoff.assess(conn, auth.source_gmail, **({"link_mail_later": True} if args.link_mail_later else {}))
        idle = {u: why for u, why in dms_handoff.nothing_owed(conn, notes).items() if u not in held}
        off = dms_handoff.no_mailbox(conn)
    ready_path = os.path.join(out_dir, "identities-ready.csv")
    ready = ready_identities(args.identities, {**held, **idle}, ready_path)
    if ready:
        # Who owes mail decides whether to run; the MAP carries every user not held. A user with nothing owed
        # today has mail tomorrow (info@, the DMS's own approval emails), and a map that lacks him is stale.
        mapped = ready_identities(args.identities, {**held, **off}, ready_path)
        ready_path = console_map(out_dir, ready_path, held) or named_by_content(ready_path, mapped)
    decision = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "ready": ready,
                "held": held, "notes": notes, "nothingOwed": sorted(idle), "identities": ready_path}
    with open(os.path.join(out_dir, "decision.json"), "w", encoding="utf-8") as fh:
        json.dump(decision, fh, indent=1)
    print(f"dms: DECISION ready={ready} held={held or 'none'} notes={notes or 'none'} "
          f"nothing owed={len(idle)}", flush=True)
    if held:
        # One incident for the decision, not one per user: 254 separate ones opened on a. -> b. (7 Dec 2026). Its first
        # line lists every held user (run_watch clears it once the DMS has delivered them all).
        reasons = "\n".join(f"- {u}: {why}" for u, why in list(held.items())[:40])
        more = f"\n... and {len(held) - 40} more" if len(held) > 40 else ""
        _incident(kind="dms_user_held", title=f"{len(held)} user(s) held back from the DMS",
                  summary=f"{HELD_PREFIX}{', '.join(sorted(held))}\n{reasons}{more}",
                  account_id=args.account_id, job_name="dms", fingerprint=f"dms_user_held:{args.account_id}",
                  severity="warn")
    if not ready and idle and not held:
        # A catch-up whose mail all went with the Delta leaves the import nothing: done, not a crash. It exited 2 and
        # read as "dms exited with code 2" plus a skipped follow-on (infinexcreation.com, 26 Dec 2026, lesson 136).
        print("dms: every user is up to date; nothing to import", flush=True)
        return 0
    if not ready:
        print("dms: no user is ready; nothing started", flush=True)
        return 2

    # The account's own ledger, named outright: dms_migrate finds its account (and its metrics file) from it.
    env = {**os.environ, "MIGRATION_DB": st.db_path}
    if args.check_only:
        rc = subprocess.call([PY, "dms_migrate.py", "--reconcile-only", "--identities", ready_path], cwd=HERE, env=env)
        return rc or align_labels(auth, st)
    base = [PY, "dms_migrate.py", "--apply", "--identities", ready_path, *passthrough]
    rc = run_confirmed(base, float(os.getenv("DMS_START_CONFIRM_MIN", "30")) * 60, env=env)
    if rc == 3:
        _incident(kind="dms_not_started", title="The DMS did not start",
                  summary=f"no import status within {os.getenv('DMS_START_CONFIRM_MIN', '30')} min; stopped",
                  account_id=args.account_id, job_name="dms", fingerprint=f"dms_not_started:{args.account_id}",
                  severity="warn")
        return 3
    if rc != 0:
        return rc
    delta = base + ([] if "--no-tally" in base else ["--no-tally"])
    rc = delta_until_zero(lambda: subprocess.call(delta, cwd=HERE, env=env),
                          dms_migrate.metrics_path(args.account_id),
                          int(os.getenv("DMS_DELTA_ATTEMPTS", "5")), args.account_id)
    if rc not in (0, REMAINDER):
        return rc
    # The import is finished. A few emails Google will not import (17 of 141,977 on account 3) are an open
    # incident and show as missing in the verify that follows; they must not hold that verify back for ever.
    return align_labels(auth, st)


def align_labels(auth, st) -> int:
    if os.getenv("DMS_ALIGN_LABELS", "1").lower() not in ("0", "false", "no"):
        import dms_label_alignment
        from db import MigrationDB
        totals = dms_label_alignment.run(auth, MigrationDB(st.db_path), st,
                                         progress=lambda m: print(m, flush=True))
        print(f"dms: labels of delivered mail aligned: {json.dumps(totals)}", flush=True)
    return 0


if __name__ == "__main__":
    import job_exit
    job_exit.run(main)      # the exit is known even if the API that started this restarted
