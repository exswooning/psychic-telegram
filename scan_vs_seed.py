"""
scan_vs_seed.py -- is the pre-migration scan right? Checked against what the seeder says it put on the source.

The seeder records each user's result three ways: seed_inventory.jsonl (one line per user as it finishes), the
manifest's per_user (written when the whole seed ends), and its log's "[user] done in ..." line. Any of them is the
reference here; the scan is each user's newest `discovery` row in the account's ledger (discover --include-mail).
Users the seed did not make are listed apart, never compared. Every difference is printed with the user, the count,
the seed's number and the scan's: an explained one is a named offset, anything else is a scan bug or a seed bug.
Read-only: it reads two local files and the ledger.

    python scan_vs_seed.py --account-id 3 --seed-log /root/seed300-*/seed.log
    python scan_vs_seed.py --account-id 3 --inventory /root/seed300-*/seed_inventory.jsonl --json out.json
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3

# What the seeder counts -> what the scan counts. Files include shortcuts on both sides (profile_seed's total_files).
METRICS = {
    "files": ("file_count", "shortcut_count"),
    "folders": ("folder_count",),
    "messages": ("messages_total",),
    "events": ("events_total",),
    "secondary_calendars": ("secondary_calendars",),
    "contacts": ("contacts_total",),
    "tasks": ("tasks_total",),
}
DONE = re.compile(r"\[(?P<user>[^\]\s]+@[^\]\s]+)\] done in [\d.]+s: (?P<files>\d+) files, (?P<folders>\d+) folders, "
                  r"\d+ comments, (?P<messages>\d+) messages, (?P<drafts>\d+) drafts, (?P<events>\d+) events, "
                  r"(?P<secondary_calendars>\d+) secondary calendars, .*?, (?P<contacts>\d+) contacts.*?, "
                  r"(?P<tasks>\d+) tasks")


def from_result(r: dict) -> dict:
    """One seeder result (inventory line or manifest per_user) as the counts compared here."""
    d, g, c = r.get("drive") or {}, r.get("gmail") or {}, r.get("calendar") or {}
    return {"files": d.get("total_files"), "folders": d.get("folders"), "messages": g.get("messages"),
            "drafts": g.get("drafts"), "events": c.get("events"), "secondary_calendars": c.get("calendars"),
            "contacts": (r.get("contacts") or {}).get("contacts"), "tasks": (r.get("tasks") or {}).get("tasks")}


def seeded(inventory: str | None = None, manifest: str | None = None, seed_log: str | None = None) -> dict:
    """user -> seeded counts; the newest record of a user wins (a rerun's line replaces its first)."""
    out: dict = {}
    if manifest:
        for r in json.load(open(manifest, encoding="utf-8")).get("per_user") or []:
            if "error" not in r:
                out[r["user"].lower()] = from_result(r)
    if inventory:
        for line in open(inventory, encoding="utf-8"):
            r = json.loads(line)
            if "error" not in r:
                out[r["user"].lower()] = from_result(r)
    if seed_log:
        for m in DONE.finditer(open(seed_log, encoding="utf-8", errors="replace").read()):
            out[m["user"].lower()] = {k: int(v) for k, v in m.groupdict().items() if k != "user"}
    return out


# What the seeder puts on a user beyond the counts it reports, each measured on the VM (28 Nov 2026, 28 users): its
# root folder MIGRATION-TEST (+1 folder; profile_seed counts the folders inside it), each secondary calendar's events
# (+3 a calendar; its "events" figure is the primary calendar's), and a department lead's department folder with its
# files (+1 folder, +DEPT_FILES files; CorpusBuilder.share_group, owned by the lead).
ROOT_FOLDERS = 1
SECONDARY_EVENTS = 2 * 3          # profile_plan: PROFILE_SECONDARY_CALENDARS x PROFILE_EVENTS_PER_SECONDARY_CALENDAR
DEPT_FILES = 4                    # profile_seed.DEPT_FILES


def department_leads(profile: str, users: int, seed: int) -> set:
    """The local parts of the department leads in the seed's plan (profile_plan.sharing: only (plans, seed) decide)."""
    import os
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "data-generator"))
    import profile_plan as pp
    plans = pp.plan(pp.load(profile), users, seed)
    width = max(3, len(str(len(plans))))
    return {f"p{i + 1:0{width}d}" for i in pp.sharing(plans, seed)["lead"].values()}


def expected(seed: dict, leads: set | None = None) -> tuple[dict, dict, list]:
    """(user -> counts the scan should find, offset -> users it applied to, users this run made nothing for)."""
    out, applied, earlier = {}, {"root folder": 0, "secondary calendars' events": 0, "department lead's folder": 0}, []
    for user, w in seed.items():
        if not any(int(v or 0) for v in w.values()):
            earlier.append(user)      # the seed's record says it created nothing here: made by an earlier seed
            continue
        e = dict(w)
        # The root is made for every seeded user, one the plan gives no files included (p025).
        e["folders"] = (e.get("folders") or 0) + ROOT_FOLDERS
        applied["root folder"] += 1
        if e.get("events"):
            # The plan's secondary-calendar events, by the plan: a user whose two calendars drew one name got all six
            # in one calendar (the seeder's fix: distinct names), so the calendar count is no guide to them.
            e["events"] += SECONDARY_EVENTS
            applied["secondary calendars' events"] += 1
        if leads and user.split("@")[0] in leads:
            e["files"] = (e.get("files") or 0) + DEPT_FILES
            e["folders"] = (e.get("folders") or 0) + 1
            applied["department lead's folder"] += 1
        out[user] = e
    return out, applied, sorted(earlier)


def scanned(conn) -> dict:
    """user -> the newest discovery row."""
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT d.* FROM discovery d JOIN (SELECT source_user, MAX(scanned_at) m FROM discovery "
                        "GROUP BY source_user) l ON d.source_user=l.source_user AND d.scanned_at=l.m").fetchall()
    return {r["source_user"].lower(): dict(r) for r in rows}


def compare(seed: dict, scan: dict) -> dict:
    per_metric = {m: {"equal": 0, "differ": [], "notScanned": 0, "seeded": 0, "found": 0} for m in METRICS}
    missing_scan = sorted(u for u in seed if u not in scan)
    for user in sorted(set(seed) & set(scan)):
        want, row = seed[user], scan[user]
        for metric, cols in METRICS.items():
            w = want.get(metric)
            if w is None:
                continue
            vals = [row.get(c) for c in cols]
            if any(v is None for v in vals):
                per_metric[metric]["notScanned"] += 1
                continue
            got = sum(int(v) for v in vals)
            pm = per_metric[metric]
            pm["seeded"] += int(w)
            pm["found"] += got
            if got == int(w):
                pm["equal"] += 1
            else:
                pm["differ"].append({"user": user, "seeded": int(w), "scanned": got, "delta": got - int(w)})
    compared = len(set(seed) & set(scan))
    exact = compared and all(not pm["differ"] and not pm["notScanned"] for pm in per_metric.values())
    return {"compared": compared, "exact": bool(exact), "notScanned": missing_scan,
            "scannedNotSeeded": sorted(u for u in scan if u not in seed), "metrics": per_metric}


def offsets(result: dict) -> dict:
    """metric -> {delta: users}: a difference shared by every differing user is an offset to name, not noise."""
    out = {}
    for metric, pm in result["metrics"].items():
        by = {}
        for d in pm["differ"]:
            by[d["delta"]] = by.get(d["delta"], 0) + 1
        if by:
            out[metric] = dict(sorted(by.items(), key=lambda x: -x[1]))
    return out


def report(result: dict) -> str:
    lines = [f"Compared {result['compared']} seeded user(s) with their newest scan: "
             + ("EXACT on every count" if result["exact"] else "differences below")]
    if result.get("offsetsApplied"):
        lines.append("  named seeder conventions added to its counts (users): " + ", ".join(
            f"{k} {v}" for k, v in result["offsetsApplied"].items()))
    if result.get("madeEarlier"):
        lines.append(f"  not comparable, made by an earlier seed (this run's record is zero): {len(result['madeEarlier'])}")
    for metric, pm in result["metrics"].items():
        lines.append(f"  {metric:20} equal {pm['equal']:4}  differ {len(pm['differ']):4}  not scanned "
                     f"{pm['notScanned']:4}  seeded {pm['seeded']:>9,}  scanned {pm['found']:>9,}")
        for d in pm["differ"][:5]:
            lines.append(f"      {d['user']}: seeded {d['seeded']:,}, scanned {d['scanned']:,} ({d['delta']:+,})")
    off = offsets(result)
    if off:
        lines.append("  differences by size (delta: users): " + "; ".join(
            f"{m} " + ", ".join(f"{k:+}: {v}" for k, v in o.items()) for m, o in off.items()))
    if result["notScanned"]:
        lines.append(f"  seeded but never scanned: {len(result['notScanned'])} (e.g. {', '.join(result['notScanned'][:3])})")
    if result["scannedNotSeeded"]:
        lines.append(f"  scanned, not made by this seed (not compared): {len(result['scannedNotSeeded'])}")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account-id", type=int, required=True)
    ap.add_argument("--inventory")
    ap.add_argument("--manifest")
    ap.add_argument("--seed-log")
    ap.add_argument("--json", help="also write the full result here")
    ap.add_argument("--profile", help="the seed's profile, to name its department leads (with --plan-users)")
    ap.add_argument("--plan-users", type=int, help="profile users in the seed's plan (its 'new profile users')")
    ap.add_argument("--plan-seed", type=int, default=0)
    ap.add_argument("--raw", action="store_true", help="compare the seeder's own counts with no conventions added")
    a = ap.parse_args(argv)
    if not (a.inventory or a.manifest or a.seed_log):
        ap.error("name the seed's record: --inventory, --manifest or --seed-log")
    from config import Settings
    conn = sqlite3.connect(f"file:{Settings(account_id=a.account_id).db_path}?mode=ro", uri=True)
    try:
        seed = seeded(a.inventory, a.manifest, a.seed_log)
        applied, earlier = {}, []
        if not a.raw:
            leads = department_leads(a.profile, a.plan_users, a.plan_seed) if a.profile and a.plan_users else None
            seed, applied, earlier = expected(seed, leads)
        result = compare(seed, scanned(conn))
        result.update(offsetsApplied=applied, madeEarlier=earlier)
    finally:
        conn.close()
    result["offsets"] = offsets(result)
    print(report(result))
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
