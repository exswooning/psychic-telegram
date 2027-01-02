"""One look at one migration: what runs, the newest runs, what is open, each person's counts and verdict, and the newest log's errors.
Reads Bitport's own records on the server; asks Google nothing and changes nothing. From the Mac, the number is the migration's:
ssh -i ~/.ssh/bitport_lenovo root@100.79.158.38 "cd /opt/bitport && .venv/bin/python -W ignore - 13" < scripts/ops/look.py"""
import glob
import json
import os
import re
import sqlite3
import sys

N = int(sys.argv[1])
AT = "/opt/bitport/"


def rows(path, sql, *args):
    with sqlite3.connect(f"file:{AT}{path}?mode=ro", uri=True, timeout=20) as c:
        return [tuple(r) for r in c.execute(sql, args)]


print("running:", rows("migration.db", "SELECT account_id, job_name, started_at FROM active_jobs") or "nothing")
for r in rows("migration.db", "SELECT at, job_name, event, rc FROM run_events WHERE account_id=? ORDER BY id DESC LIMIT 6", N):
    print("  ", *r)
for r in rows("migration.db", "SELECT id, title, substr(summary, 1, 260) FROM incidents WHERE resolved_at IS NULL AND account_id=?", N):
    print("open:", *r)
counts = {}
for who, kind, status, n in rows(f"data/accounts/{N}/migration.db",
                                 "SELECT source_user, item_type, status, count(*) FROM audit_log GROUP BY 1, 2, 3"):
    if (kind in ("message", "file", "event", "contact") and status in ("SUCCESS", "DELIVERED_BY_DMS")) or re.search("FAIL|OWED|NO_SERVICE", status):
        counts.setdefault(who, []).append(f"{kind} {status} {n}")
try:
    gate = json.load(open(f"{AT}logs/reports/{N}/parity-gate-latest.json"))
except FileNotFoundError:
    gate = {"perUser": {}, "verdict": "not checked yet", "asOf": ""}
for who in sorted(set(counts) | set(gate["perUser"])):
    print(who, gate["perUser"].get(who, "not checked"), "|", "; ".join(counts.get(who, [])))
print("check:", gate["verdict"], gate["asOf"], "differences", len(gate.get("differences", ())))
logs = sorted(glob.glob(f"{AT}logs/jobs/{N}/runs/*.log"), key=os.path.getmtime)
if logs:
    print("log:", logs[-1])
    bad = [line.rstrip()[:240] for line in open(logs[-1], errors="replace") if re.search(r"ERROR|CRITICAL|Traceback|FAILED", line)]
    print(*bad[-12:], sep="\n")
