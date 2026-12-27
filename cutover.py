"""
cutover.py -- the checklist after a recorded domain switch (the cutover assistant on the Migration page). Read-only.

A switch (domain_rename.py: the client moved its domain to the new Workspace) ends a migration. What is left:

  1. the final Delta -- it starts by itself (domain_rename.owe_final_run, then the API's sweep): owed, running, done
  2. mail DNS for the domain the new Workspace now carries: MX at Google, SPF, DKIM, DMARC (mail_dns.assess)
  3. each person's signature on their NEW primary address. The final Delta carries the old account's default
     signature; a named one with the defaults on "No signature" is invisible to Google's API (designzgenius,
     lesson 92), so a signature blank on both sides is a question for the person, never a pass
  4. the apps people signed into with Google, from both audit logs (third_party_scan.py): who has not signed back in
  5. approval -- the operator's click on the Lifecycle page, never automatic

Items 2-4 read Google and are saved (logs/reports/<account>/cutover-latest.json): the API's domain-rename sweep
checks once the final Delta has finished, and "Check again" on the page checks on demand. Items 1 and 5 are read
live each time the page asks.

  python cutover.py --account-id 11
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import control_plane_db as cpdb
import mail_dns

HERE = Path(__file__).resolve().parent
OK, WAITING, ACTION, ERROR, UNKNOWN = "ok", "waiting", "action", "error", "unknown"
_DNS_STATUS = {mail_dns.OK: OK, mail_dns.WARN: ACTION, mail_dns.STOP: ERROR, mail_dns.UNKNOWN: UNKNOWN}
NOT_CHECKED = {"status": UNKNOWN, "detail": "not checked yet", "rows": []}


def _path(account_id: int) -> Path:
    return HERE / "logs" / "reports" / str(account_id) / "cutover-latest.json"


def _worst(statuses) -> str:
    s = set(statuses)
    return next((x for x in (ERROR, ACTION, UNKNOWN, WAITING) if x in s), OK)


def switch(account_id: int) -> dict | None:
    """The account's domain switch: {recordedAt, appliedAt (None until every side is applied), sides}."""
    try:
        with cpdb.ro() as c:
            rows = c.execute("SELECT side, from_domain, to_domain, recorded_at, applied_at FROM domain_renames "
                             "WHERE account_id=? ORDER BY id", (account_id,)).fetchall()
    except sqlite3.OperationalError:      # an install before migration 018
        return None
    if not rows:
        return None
    applied = [r["applied_at"] for r in rows if r["applied_at"]]
    return {"recordedAt": max(r["recorded_at"] for r in rows),
            "appliedAt": max(applied) if len(applied) == len(rows) else None,
            "sides": {r["side"]: {"from": r["from_domain"], "to": r["to_domain"]} for r in rows}}


def _config(account_id: int) -> dict:
    with cpdb.ro() as c:
        rows = c.execute("SELECT side, domain, db_path FROM tenant_configs WHERE account_id=?", (account_id,)).fetchall()
    return {"domain": next((r["domain"] for r in rows if r["side"] == "target"), None),
            "db_path": next((r["db_path"] for r in rows if r["db_path"]), None)}


def final_delta(account_id: int, since: str, db_path: str | None) -> dict:
    """How the final Delta ended: the first one after the switch that exited 0, else the newest one started. Reading
    only the first kept the page on "run a Delta again" after a second had succeeded (lesson 158)."""
    import domain_rename
    if db_path and os.path.exists(domain_rename._final_path(db_path, account_id)):
        return {"status": WAITING, "detail": "owed: it starts by itself within ten minutes, once nothing else of "
                                             "this migration runs"}
    with cpdb.ro() as c:
        s = f = None
        for row in c.execute("SELECT id, pid, at FROM run_events WHERE account_id=? AND job_name='delta' "
                             "AND event='started' AND at>=? ORDER BY id", (account_id, since)).fetchall():
            s, f = row, c.execute("SELECT at, rc, detail FROM run_events WHERE account_id=? AND job_name='delta' "
                                  "AND event='finished' AND COALESCE(pid,-1)=COALESCE(?,-1) AND id>? ORDER BY id "
                                  "LIMIT 1", (account_id, row["pid"], row["id"])).fetchone()
            if f and f["rc"] == 0:
                break
    if not s:
        return {"status": ERROR, "detail": "not started, and none is owed: start a Delta of all services"}
    if not f:
        return {"status": WAITING, "detail": "running", "at": s["at"]}
    if f["rc"] == 0:
        return {"status": OK, "detail": "finished", "at": f["at"]}
    if f["rc"] is None:      # the observer saw the process gone (designzgenius's final Delta, 17 Dec 2026)
        return {"status": UNKNOWN, "detail": f"ended; {f['detail'] or 'no exit code was recorded'}: read the end of "
                                             "its log", "at": f["at"]}
    return {"status": ERROR, "detail": f"ended with exit code {f['rc']}: read its log, then run a Delta again",
            "at": f["at"]}


def dns(domain: str, lookup=mail_dns.dig) -> dict:
    rows = [{"label": r["title"], "status": _DNS_STATUS[r["level"]], "detail": r["detail"]}
            for r in mail_dns.assess(domain, lookup)]
    bad = [r["label"] for r in rows if r["status"] != OK]
    return {"status": _worst(r["status"] for r in rows),
            "detail": "; ".join(bad) or "MX, SPF, DKIM and DMARC are right for Google", "rows": rows}


def _send_as(svc) -> list[dict]:
    return svc.users().settings().sendAs().list(userId="me").execute().get("sendAs", [])


def _signed(entry: dict) -> bool:
    return bool((entry.get("signature") or "").strip())


def _signature(auth, src: str, tgt: str) -> tuple[str, str]:
    try:
        have = _send_as(auth.target_gmail(tgt))
    except Exception as exc:      # noqa: BLE001 - named per person, never a pass
        return UNKNOWN, f"the new mailbox's addresses could not be read: {str(exc)[:160]}"
    primary = next((e for e in have if e.get("isPrimary")), {})
    new = primary.get("sendAsEmail") or tgt
    if _signed(primary):
        return OK, f"set on {new}"
    elsewhere = [e.get("sendAsEmail") for e in have if not e.get("isPrimary") and _signed(e)]
    if elsewhere:
        return ACTION, f"set on {', '.join(elsewhere)}, not on the new address {new}: copy it there in Gmail's settings"
    try:
        old = any(_signed(e) for e in _send_as(auth.source_gmail(src)) if e.get("isPrimary"))
    except Exception as exc:      # noqa: BLE001
        return UNKNOWN, f"none on {new}; the old account could not be read: {str(exc)[:120]}"
    if old:
        return ERROR, (f"the old account has one, {new} has none: a Delta of Gmail carries it "
                       "(needs gmail.settings.basic on both Workspaces)")
    return ACTION, ("none on either side: ask whether they used one -- a named Gmail signature is invisible to "
                    "Google's API (lesson 92), so it was never carried; they set it again in Gmail's settings")


def signatures(auth, pairs) -> dict:
    rows = []
    for src, tgt in pairs:
        st, why = _signature(auth, src, tgt)
        rows.append({"label": tgt, "status": st, "detail": why})
    n = {s: sum(r["status"] == s for r in rows) for s in (OK, ACTION, ERROR, UNKNOWN)}
    said = [f"{n[OK]} set", f"{n[ERROR]} not carried", f"{n[ACTION]} to ask about or move", f"{n[UNKNOWN]} not read"]
    return {"status": _worst(r["status"] for r in rows) if rows else OK,
            "detail": ", ".join(s for s in said if not s.startswith("0 ")) or "nobody mapped", "rows": rows}


def apps(events) -> dict:
    """events(side) -> the audit log's events for that side (third_party_scan._reports_events)."""
    import third_party_scan as tps
    try:
        used = tps.google_apps(events("source"))
    except Exception as exc:      # noqa: BLE001
        return {"status": UNKNOWN, "detail": f"the old Workspace's audit log could not be read: {str(exc)[:160]}",
                "rows": []}
    if not used:
        return {"status": OK, "detail": "nobody signed into an app with Google in the last 180 days", "rows": []}
    try:
        missing = tps.not_reconnected(used, tps.google_apps(events("target")))
        after = ""
    except Exception as exc:      # noqa: BLE001 - the list still stands; who signed back in is not known
        missing, after = None, ("; who signed back in is not known: the new Workspace's audit log could not be read "
                                f"({str(exc)[:120]}) -- it needs admin.reports.audit.readonly, the operator's go")
    rows = []
    for person, names in tps.by_user(used).items():
        if missing is None:
            rows.append({"label": person, "status": ACTION, "detail": "used " + ", ".join(names) + ": sign back in"})
        elif missing.get(person):
            rows.append({"label": person, "status": ACTION,
                         "detail": "not signed back in yet: " + ", ".join(missing[person])})
        else:
            rows.append({"label": person, "status": OK, "detail": "signed back in to " + ", ".join(names)})
    todo = sum(r["status"] != OK for r in rows)
    return {"status": ACTION if todo else OK, "rows": rows,
            "detail": f"{len(used)} app(s), {len(rows)} person(s); {todo} still to sign back in" + after}


def approval(account_id: int) -> dict:
    import lifecycle
    s = lifecycle.state(account_id)
    if s.get("approved_at"):
        return {"status": OK, "detail": f"approved by {s.get('approved_by')}", "at": s["approved_at"]}
    return {"status": ACTION, "detail": "once the client confirms, approve it on the Lifecycle page: Bitport then "
                                        "stops watching and removes its own access 30 days later"}


def view(account_id: int) -> dict:
    """What the Migration page shows: nothing before a switch is recorded."""
    sw = switch(account_id)
    approved = approval(account_id)
    if not sw or (not sw["appliedAt"] and approved["status"] == OK):
        return {"accountId": account_id, "switch": None}
    if not sw["appliedAt"]:
        return {"accountId": account_id, "switch": sw, "items": [
            {"key": "switch", "title": "Domain switch", "status": WAITING, "rows": [],
             "detail": "recorded; Bitport applies it once Google shows both Workspaces renamed"}]}
    cfg = _config(account_id)
    try:
        saved = json.loads(_path(account_id).read_text())
    except (OSError, ValueError):
        saved = {}
    domain = (sw["sides"].get("target") or {}).get("to") or cfg["domain"]
    return {"accountId": account_id, "switch": sw, "checkedAt": saved.get("checkedAt"), "items": [
        {"key": "finalDelta", "title": "Final Delta", "rows": [], **final_delta(account_id, sw["appliedAt"],
                                                                                cfg["db_path"])},
        {"key": "dns", "title": f"Mail DNS for {domain}", **saved.get("dns", NOT_CHECKED)},
        {"key": "signatures", "title": "Signatures on the new addresses", **saved.get("signatures", NOT_CHECKED)},
        {"key": "apps", "title": "Apps people signed into with Google", **saved.get("apps", NOT_CHECKED)},
        {"key": "approval", "title": "Approval", "rows": [], **approved}]}


def check(account_id: int, *, settings=None, auth=None, events=None, lookup=mail_dns.dig) -> dict:
    """Read DNS, signatures and apps now and save them; then the page's view. Nothing before a switch is applied."""
    sw = switch(account_id)
    if not sw or not sw["appliedAt"]:
        return view(account_id)
    if settings is None:
        from config import Settings
        settings = Settings(account_id=account_id)
    if auth is None:
        from auth import AuthManager
        auth = AuthManager(settings)
    if events is None:
        import third_party_scan
        events = lambda side: third_party_scan._reports_events(settings, side, 180)      # noqa: E731
    from db import MigrationDB
    db = MigrationDB(_config(account_id)["db_path"] or settings.db_path)
    try:
        pairs = [(r[0], r[1]) for r in db.identity_pairs()]
    finally:
        db.close()
    domain = (sw["sides"].get("target") or {}).get("to") or _config(account_id)["domain"] or settings.target_domain
    # The control plane's own time format (run_events.at), so due() compares like with like.
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    saved = {"checkedAt": now, "dns": dns(domain, lookup),
             "signatures": signatures(auth, pairs), "apps": apps(events)}
    _path(account_id).parent.mkdir(parents=True, exist_ok=True)
    _path(account_id).write_text(json.dumps(saved, indent=1))
    return view(account_id)


def due() -> list[int]:
    """Accounts whose final Delta has ended since the checklist was last read: the sweep checks each once."""
    try:
        with cpdb.ro() as c:
            ids = [r[0] for r in c.execute("SELECT DISTINCT account_id FROM domain_renames WHERE applied_at IS NOT NULL")]
    except sqlite3.OperationalError:
        return []
    out = []
    for aid in ids:
        v = view(aid)
        final = next((i for i in v.get("items", []) if i["key"] == "finalDelta"), {})
        approved = next((i for i in v.get("items", []) if i["key"] == "approval"), {}).get("status") == OK
        if final.get("at") and final["status"] != WAITING and not approved and (v.get("checkedAt") or "") < final["at"]:
            out.append(aid)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--account-id", type=int, required=True)
    a = ap.parse_args(argv)
    v = check(a.account_id)
    if not v.get("switch"):
        print("no domain switch recorded for this migration")
        return 0
    for it in v["items"]:
        print(f"{it['status']:8} {it['title']}: {it['detail']}")
        for r in it.get("rows", []):
            if r["status"] != OK:
                print(f"           {r['status']:8} {r['label']}: {r['detail']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
