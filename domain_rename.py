"""
domain_rename.py -- carry one account's migration across a primary-domain rename.

The case (account 7, Nov 2026): Drive is copied dharan.gov.np -> new.mdharan.com, then
the operator renames both tenants in Google -- the source to old.mdharan.com (dharan.gov.np
leaves it), the target to dharan.gov.np. Delegation is per Google customer, so the one key
keeps working; everything Bitport keeps by address does not: every ledger row is keyed by
email, the ledger's pair stamp no longer matches (db.claim_for_pair would archive it and the
next run re-copy all of Drive), the source's government protection would not cover its new
name, and the domain guard would refuse every write into a target called dharan.gov.np.

  plan    records the rename (control-plane table domain_renames, kept for good); from
          that moment the source's new name is government too (domain_guard.is_government)
  detect  asks Google, per side, as that side's admin under the NEW name: does the new
          address exist as this tenant's admin, and has the old one stopped being primary?
          And has everyone else in the migration left the old name too (each person is renamed by themselves)?
          pending / moving / renamed / unknown -- any error is unknown, never a guess
  apply   (no job running, or --stop-jobs) backs the ledger up, rewrites every address in
          every text column of every table -- source side first, then target, because the
          target's new name is the source's old one -- re-stamps the pair, and points the
          account's tenant_configs at the new names
  status  the plan as recorded
  watch   (no plan needed) each configured side's admin, every sweep: records its permanent Google id
          while healthy; when it has moved to another domain (found by the old address or, on a source
          that dropped the domain, by that id) records the rename plan; gone with no id: an error incident

A source without an administrator (each person signed in for themselves) is asked through those sign-ins: every renewal names
the account as it is called today. Once nobody is on the domain any more, the source has switched. When none of them is accepted
any more, which is how a deleted Workspace reads, and the new one has the domain, nobody can say what the old one is called: it
goes by old.<domain> in the ledger, and there is no final Delta (lesson 283).

The API runs auto_step each oversight sweep for an account with a plan not yet applied:
when both sides read renamed it stops the account's jobs, applies, and says which run picks
the work up again (api_server._domain_rename_sweep).

  python domain_rename.py plan --account-id 7 --source dharan.gov.np:old.mdharan.com \
      --target new.mdharan.com:dharan.gov.np
  python domain_rename.py status|detect --account-id 7
  python domain_rename.py apply --account-id 7 [--dry-run] [--stop-jobs]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timezone

import control_plane_db as cpdb
import domain_guard
import job_admission

USER_RO = "https://www.googleapis.com/auth/admin.directory.user.readonly"
SIDES = ("source", "target")
STOP_WAIT_SEC = int(os.getenv("DOMAIN_RENAME_STOP_WAIT_SEC", "1800"))
_norm = domain_guard._norm


def plans(account_id: int, pending_only: bool = False) -> list[dict]:
    with cpdb.ro() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM domain_renames WHERE account_id=?"
            + (" AND applied_at IS NULL" if pending_only else "") + " ORDER BY id", (account_id,))]


def accounts_pending() -> list[int]:
    """Accounts with a rename planned and not applied -- except approved ones (see watched_accounts): account 2's
    rename, planned by the watch before its approval, kept being retried and failing after it (25 Dec 2026)."""
    try:
        with cpdb.ro() as c:
            return [r[0] for r in c.execute(
                "SELECT DISTINCT r.account_id FROM domain_renames r LEFT JOIN migration_lifecycle l "
                "ON l.account_id = r.account_id WHERE r.applied_at IS NULL AND l.approved_at IS NULL")]
    except sqlite3.OperationalError:      # an install before migration 018
        return []


def _configs(account_id: int) -> dict:
    with cpdb.ro() as c:
        return {r["side"]: dict(r) for r in c.execute(
            "SELECT side, domain, admin_email, sa_key_path, db_path FROM tenant_configs WHERE account_id=?",
            (account_id,))}


def _alone(account_id: int):
    """The account's Settings when its source has no administrator and each person signed in for themselves, else None."""
    from config import Settings
    if not _configs(account_id):      # an account that was deleted: its switch stays on record
        return None
    st = Settings(account_id=account_id)
    return st if st.source_auth == "user" else None


def plan(account_id: int, renames: dict, by: str) -> list[dict]:
    """Record `renames` ({side: (from, to)}) for the account. Each side's from must be what
    it is configured with now; its admin keeps the same local part under the new name."""
    if plans(account_id, pending_only=True):
        raise ValueError(f"account {account_id} already has a rename planned and not applied")
    cfg = _configs(account_id)
    rows = []
    for side, (frm, to) in renames.items():
        frm, to = _norm(frm), _norm(to)
        have = cfg.get(side) or {}
        if not frm or not to or frm == to:
            raise ValueError(f"{side}: a rename needs two different domains")
        if _norm(have.get("domain")) != frm:
            raise ValueError(f"{side} is configured as {have.get('domain')!r}, not {frm}")
        admin = (have.get("admin_email") or "").strip().lower()
        if not admin.endswith("@" + frm) and not (side == "source" and _alone(account_id)):
            raise ValueError(f"{side} admin {admin!r} is not on {frm}")
        rows.append((account_id, side, frm, to, admin.split("@")[0] or "-", by or "operator"))
    with cpdb.rw() as c:
        c.executemany("INSERT INTO domain_renames (account_id, side, from_domain, to_domain, "
                      "admin_local, recorded_by) VALUES (?,?,?,?,?,?)", rows)
        # The source's new name is a source for good, like its old one (migration 013).
        c.executemany("INSERT OR IGNORE INTO source_domain_protections(domain) VALUES (?)",
                      [(r[3],) for r in rows if r[1] == "source"])
    domain_guard.forget_renames()
    return plans(account_id, pending_only=True)


# -- detect ------------------------------------------------------------------------------
def _lookup(key_path: str, subject: str, user_key: str) -> dict | None:
    """users.get as `subject`, with that side's key. None: the address does not resolve
    in this tenant (404, or 403 for a user of another customer). Anything else raises."""
    import google_auth_httplib2
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError

    from auth import _http
    creds = service_account.Credentials.from_service_account_file(
        key_path, scopes=[USER_RO]).with_subject(subject)
    d = build("admin", "directory_v1", http=google_auth_httplib2.AuthorizedHttp(creds, http=_http(60)),
              cache_discovery=False)
    try:
        return d.users().get(userKey=user_key, fields="id,primaryEmail,customerId").execute()
    except HttpError as exc:
        if exc.resp.status == 404 or (exc.resp.status == 403 and b"Not Authorized" in (exc.content or b"")):
            return None
        raise


def _primary(u) -> str:
    return ((u or {}).get("primaryEmail") or "").strip().lower()


def _unreachable(exc: BaseException) -> bool:
    """Google could not be reached at all (DNS, routing, a timeout): that says nothing about a rename."""
    import resilience
    return resilience.network_down(exc) or isinstance(exc, TimeoutError) or "timed out" in str(exc).lower()


def _people(path: str, side: str, domain: str) -> list[str]:
    """The migration's people on `domain`, as its ledger names them: whom a run reads or writes."""
    try:
        with cpdb.ro(path) as c:
            return [r[0] for r in c.execute(f"SELECT DISTINCT lower({side}_email) FROM identity_map WHERE entity_type='user' "
                                            f"AND lower({side}_email) LIKE ? ORDER BY 1", ("%@" + domain,))]
    except sqlite3.Error:      # no ledger yet
        return []


def side_state(p: dict, key_path: str, lookup=_lookup, people=()) -> tuple[str, str]:
    """(pending|moving|renamed|unknown, why) for one planned side. renamed needs the new address
    to be this tenant's (the customer id read while it was pending) and primary, and the
    old one gone or only an alias; pending needs the old one still primary here. moving: the admin has
    moved, but some of `people` (their old addresses) have not. Google renames each person by themselves;
    a run in between would find no account under the new name and make a second one (lesson 206)."""
    old, new = f"{p['admin_local']}@{p['from_domain']}", f"{p['admin_local']}@{p['to_domain']}"
    cust = p.get("customer_id")
    try:
        u = lookup(key_path, new, new)
    except Exception:      # noqa: BLE001 - no token as the new address: not renamed (yet)
        u = None
    if u and cust and u.get("customerId") == cust and _primary(u) == new:
        try:
            o = lookup(key_path, new, old)
            left = [e for e, x in ((e, lookup(key_path, new, e)) for e in people)
                    if _primary(x) == e and x.get("customerId") == cust]
        except Exception as exc:      # noqa: BLE001
            return ("unreachable" if _unreachable(exc) else "unknown"), f"{new} exists, but the old addresses could not be read: {exc}"[:300]
        if o is None or (o.get("customerId") == cust and _primary(o) != old):
            if left:
                return "moving", ", ".join(left[:10]) + (f" and {len(left) - 10} more" if len(left) > 10 else "")
            return "renamed", f"{new} is this tenant's admin; {old} " + (
                "no longer resolves" if o is None else f"is an alias of {_primary(o)}")
        return "unknown", f"{new} exists and {old} still reads as {_primary(o)}"
    # Not provably renamed here (the new address may be another tenant's: dharan's own
    # info@ lives on the source until the rename). Pending needs the old one still primary.
    try:
        o = lookup(key_path, old, old)
    except Exception as exc:      # noqa: BLE001
        return ("unreachable" if _unreachable(exc) else "unknown"), f"neither {new} nor {old} could be read: {exc}"[:300]
    if o and _primary(o) == old and o.get("customerId") and (not cust or o["customerId"] == cust):
        if not cust:
            with cpdb.rw() as c:
                c.execute("UPDATE domain_renames SET customer_id=? WHERE id=? AND customer_id IS NULL",
                          (o["customerId"], p["id"]))
        return "pending", f"{old} is still the primary address"
    return "unknown", f"{old} reads as {_primary(o) or 'nothing'}"


def _today(settings) -> dict[str, str] | None:
    """{who signed in: their account's address now}, of a source without an administrator. Whose sign-in has ended is not in
    it; None when Google did not say of somebody."""
    import user_signin
    got = user_signin.tried(settings)
    return None if any(bad is None for bad, _ in got.values()) else {who: now for who, (bad, now) in got.items() if bad == ""}


def _signins_state(p: dict, settings) -> tuple[str, str]:
    """side_state() for such a source."""
    now = _today(settings)
    if now is None:
        return "unreachable", "Google did not say what everyone who signed in is called now"
    left = [a for a in now.values() if a.endswith("@" + p["from_domain"])]
    if left:
        return "moving" if len(left) < len(now) else "pending", ", ".join(left[:10]) + (
            f" and {len(left) - 10} more" if len(left) > 10 else "")
    return "renamed", f"nobody who signed in has an address on {p['from_domain']} any more"


def detect(account_id: int, lookup=_lookup) -> dict:
    from config import Settings
    st = Settings(account_id=account_id)
    keys = {"source": st.source_sa_key, "target": st.target_sa_key}
    out = {}
    for p in plans(account_id, pending_only=True):
        state, why = _signins_state(p, st) if p["side"] == "source" and st.source_auth == "user" else side_state(
            p, keys[p["side"]], lookup, _people(st.db_path, p["side"], p["from_domain"]))
        out[p["side"]] = {"state": state, "detail": why, "from": p["from_domain"], "to": p["to_domain"]}
    return out


# -- watch: a switch nobody recorded (17 Dec 2026) ----------------------------------------
# designzgenius's operator moved designzgenius.com into the new tenant by hand mid catch-up; with no
# plan recorded nothing looked, and the catch-up only held its users as "source check could not run".
# Every configured side is now watched each sweep. While its admin reads healthy, the admin's permanent
# Google id is kept (a token can name the id as its subject: proven on d.designzgenius.com 17 Dec), so
# after a switch the old tenant is still reachable and says its new name.
WATCH_FILE = "domain_watch.json"


def _watch_path(cfg: dict) -> str | None:
    base = next((c.get("db_path") for c in cfg.values() if c.get("db_path")), None)
    return os.path.join(os.path.dirname(base), WATCH_FILE) if base else None


def admin_id(account_id: int, side: str) -> str | None:
    """The permanent Google id of that side's admin, as the watch last read it under the address configured now. A
    token can name it, whatever the admin is called today."""
    cfg = _configs(account_id)
    try:
        seen = json.load(open(_watch_path(cfg) or "", encoding="utf-8")).get(side) or {}
    except (OSError, ValueError):
        return None
    return seen.get("id") if seen.get("email") == ((cfg.get(side) or {}).get("admin_email") or "").strip().lower() else None


def _gone(exc: BaseException) -> bool:
    """Google's refusal of a subject that no longer exists in that tenant."""
    return "invalid email or user id" in str(exc).lower()


def watched_accounts() -> list[int]:
    """Accounts with an admin and a key on a side, except those the operator approved as finished: a signed-off
    migration's ledger is never rewritten, and watching it only reran rename jobs that could not apply (account 2,
    gorkhatweed, after its domain switch: three times in a week, each followed by two not-ready errors)."""
    with cpdb.ro() as c:
        return [r[0] for r in c.execute(
            "SELECT DISTINCT t.account_id FROM tenant_configs t LEFT JOIN migration_lifecycle l "
            "ON l.account_id = t.account_id WHERE COALESCE(t.admin_email,'')<>'' "
            "AND COALESCE(t.sa_key_path,'')<>'' AND COALESCE(t.domain,'')<>'' AND l.approved_at IS NULL")]


def _watch_side(side: str, cfg: dict, seen: dict, lookup) -> tuple[str, str | None, str, str | None]:
    """(ok|switched|lost|unknown|unreachable|skip, new domain, why, customer id) for one configured side.
    Records the admin's id in `seen` while the admin reads as itself."""
    admin, dom, key = (cfg.get("admin_email") or "").strip().lower(), _norm(cfg.get("domain")), cfg.get("sa_key_path")
    if not admin or not dom or not key or not os.path.exists(key):
        return "skip", None, "no admin or key", None
    refused = None
    try:
        u = lookup(key, admin, admin)
    except Exception as exc:      # noqa: BLE001
        if _unreachable(exc):
            return "unreachable", None, str(exc)[:200], None
        u, refused = None, None if _gone(exc) else exc
    if u and _primary(u) == admin:
        old = seen.get(side) or {}
        if u.get("id") and (old.get("id") != u["id"] or old.get("email") != admin):
            seen[side] = {"email": admin, "id": u.get("id"), "customerId": u.get("customerId")}
        return "ok", None, "", None
    rec = seen.get(side) or {}
    if not u:
        # Gone, or refused: once the other Workspace has the domain, the address is somebody's there, and Google says
        # "unauthorized_client" instead. The id still finds this side's admin.
        if not rec.get("id") or rec.get("email") != admin:
            if refused:
                return "unknown", None, f"{admin} could not be read: {refused}"[:300], None
            return "lost", None, f"{admin} no longer exists in the {side} tenant, and its permanent id was never recorded", None
        try:
            u = lookup(key, rec["id"], rec["id"])
        except Exception as exc:      # noqa: BLE001
            return ("unreachable" if _unreachable(exc) else "unknown" if refused else "lost"), None, (
                f"{admin} is gone and its id {rec['id']} could not be read: {exc}"[:300]), None
    now = _primary(u)
    if rec.get("customerId") and (u or {}).get("customerId") != rec["customerId"]:
        return "lost", None, f"{admin} now reads as {now or 'nothing'} in another Google customer", None
    local, _, new = now.partition("@")
    if not new or new == dom:
        return "unknown", None, f"{admin} reads as {now or 'nothing'}", None
    if local != admin.split("@")[0]:
        return "unknown", None, f"{admin} is now {now}: a different name, not only a different domain", None
    return "switched", new, f"{admin} is now {now}", (u or {}).get("customerId")


def _watch_signins(settings) -> tuple[str, str | None, str, None]:
    """_watch_side() for a source without an administrator. "ended": nobody's sign-in is accepted any more."""
    import oauth_store
    now, dom = _today(settings), _norm(settings.source_domain)
    if now is None:
        return "unreachable", None, "Google did not say what everyone who signed in is called now", None
    if any(a.endswith("@" + dom) for a in now.values()):      # somebody is still there: not yet, or not at all
        return "ok", None, "", None
    if not now and not oauth_store.signed_in(settings.user_token_dir, oauth_store.REFUSED):
        return "unknown", None, "nobody has signed in there", None
    if not now:
        return "ended", None, "nobody's sign-in is accepted there any more", None
    return "switched", Counter(a.partition("@")[2] for a in now.values()).most_common(1)[0][0], ", ".join(
        f"{who} is now {a}" for who, a in list(now.items())[:3]), None


def watch(account_id: int, lookup=_lookup) -> dict:
    """One look at every configured side. A side whose admin now lives on another domain is recorded as a
    planned rename (with the tenant id read now), so auto_step applies it once Google shows it complete; a
    side whose admin is gone with no way to find its new name opens an error incident naming the fix."""
    if plans(account_id, pending_only=True):
        return {"state": "planned"}
    cfg = _configs(account_id)
    path = _watch_path(cfg)
    try:
        seen = json.load(open(path, encoding="utf-8")) if path and os.path.exists(path) else {}
    except (OSError, ValueError):
        seen = {}
    before = json.dumps(seen, sort_keys=True)
    alone = _alone(account_id)
    out = {side: _watch_signins(alone) if alone and side == "source" else _watch_side(side, cfg[side], seen, lookup)
           for side in SIDES if side in cfg}
    if path and json.dumps(seen, sort_keys=True) != before:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(seen, fh, indent=1)
    switched = {s: (cfg[s]["domain"], r[1]) for s, r in out.items() if r[0] == "switched"}
    freed = _norm((cfg.get("source") or {}).get("domain"))
    if freed and "source" not in switched and _norm(switched.get("target", ("", ""))[1]) == freed:
        # The new Workspace has the old one's domain, so the old one has another name by now. The target recorded alone
        # can never be applied, for the source's rows still carry it: gorkhatweed's was refused 734 times (lesson 206).
        if out["source"][0] in ("ok", "unreachable"):
            switched = {}                 # Google has not shown both sides yet: the next look decides
        elif out["source"][0] == "ended":
            switched["source"] = (cfg["source"]["domain"], f"old.{freed}")      # a name for the lists only
            out["source"] = ("switched", f"old.{freed}", out["source"][2] + ", so Bitport's lists call it that", None)
        else:
            out["source"] = ("lost", None, f"{freed} is the new Workspace's now, and what the old one is called could not "
                                           f"be read: {out['source'][2]}"[:400], None)
    lost = [s for s, r in out.items() if r[0] == "lost"]
    if switched and lost:
        # A target found renamed onto the lost source's old name must not be applied alone (apply refuses a
        # merge): both sides are recorded together, once a person names the source's new domain.
        for s in lost:
            out[s] = (out[s][0], None, out[s][2] + "; also seen: " + "; ".join(
                f"{x}: {cfg[x]['domain']} -> {new}" for x, (_, new) in switched.items()), None)
        switched = {}
    if switched:
        plan(account_id, switched, "domain watch")
        with cpdb.rw() as c:
            for s, r in out.items():
                if r[0] == "switched" and r[3]:
                    c.execute("UPDATE domain_renames SET customer_id=? WHERE account_id=? AND side=? "
                              "AND applied_at IS NULL", (r[3], account_id, s))
        _incident(account_id, "watch-switched", "Domain switch detected",
                  "; ".join(f"{s}: {cfg[s]['domain']} -> {new} ({out[s][2]})" for s, (_, new) in switched.items())
                  + ". Recorded; the rename sweep stops this account's jobs and rewrites its ledger once Google "
                  "shows the switch complete.", "warn")
    for s, r in out.items():
        if r[0] == "lost":
            _incident(account_id, f"watch-lost-{s}", f"The {s} domain {cfg[s]['domain']} no longer answers",
                      f"{r[2]}. Every run of this account will fail. If the domain was switched, record it: "
                      f"python domain_rename.py plan --account-id {account_id} --{s} {cfg[s]['domain']}:NEW_DOMAIN"
                      + "".join(f" --{x} {cfg[x]['domain']}:{out[x][1]}" for x in out if out[x][0] == "switched"),
                      "error")
    return {s: {"state": r[0], "to": r[1], "detail": r[2]} for s, r in out.items()}


# -- apply -------------------------------------------------------------------------------
def _rewriter(frm: str, to: str):
    """'@frm' -> '@to' anywhere in a text (an address, a JSON payload), and a value that is
    just the domain; '@frm.other' and 'x.frm' are other domains and stay. Two whole addresses: one person's
    (people_left)."""
    before, new = (r"(?<![\w.%+'-])", to) if "@" in frm else ("@", "@" + to)
    at = re.compile(before + re.escape(frm) + r"(?![a-z0-9-]|\.[a-z0-9])", re.I)

    def fn(v):
        if not isinstance(v, str):
            return v
        return to if _norm(v) == frm else at.sub(new, v)
    return fn


# Whose row it is, or which Workspace's. Anywhere else a domain is only mentioned: a saved email's sender, an error text.
_WHOSE = re.compile(r"(^|_)(user|email|domain|owner)$")


def _rewrite(conn, steps: list[dict], write: bool) -> list[dict]:
    """Every column of every table, step by step; {side, from, to, rows, columns}. Before a
    step writes, no row may belong to its new name -- two tenants' rows would merge. A mention of it is no obstacle:
    the old Workspace gives the domain up first, and what is noted before the new one takes it, minutes or days later,
    quotes it (old mail keeps its sender). Refused for that, the second half would never have been applied (lesson 206)."""
    cols = [(t, c[1]) for (t,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
        for c in conn.execute(f'PRAGMA table_info("{t}")').fetchall()]
    out = []
    for p in steps:
        frm, to = p["from_domain"], p["to_domain"]
        rw, probe = _rewriter(frm, to), _rewriter(to, "\0")
        conn.create_function("bp_rename", 1, rw, deterministic=True)
        conn.create_function("bp_has_to", 1, lambda v: int(isinstance(v, str) and probe(v) != v),
                             deterministic=True)
        conn.create_function("bp_has_from", 1, lambda v: int(isinstance(v, str) and rw(v) != v),
                             deterministic=True)
        if write:
            if p["side"] == "source" and ("colleague_map", "source_email") in cols:
                # Noted half way through, or a colleague's former address (people_left): from here on the ledger itself says
                # whose it is.
                conn.execute("DELETE FROM colleague_map WHERE source_email=? OR source_email LIKE ?", (to, "%@" + to))
            clash = [f"{t}.{c}" for t, c in cols if _WHOSE.search(c) and conn.execute(
                f'SELECT 1 FROM "{t}" WHERE typeof("{c}")=\'text\' AND instr(lower("{c}"), ?) > 0 '
                f'AND bp_has_to("{c}") LIMIT 1', (to,)).fetchone()]
            if clash:
                raise ValueError(f"{to} already appears in {', '.join(clash[:5])}: renaming {frm} to it "
                                 "would merge two tenants' rows")
        hits = {}
        for t, c in cols:
            where = f'WHERE typeof("{c}")=\'text\' AND instr(lower("{c}"), ?) > 0 AND bp_has_from("{c}")'
            # OR REPLACE: the same item noted under both names becomes one row.
            n = (conn.execute(f'UPDATE OR REPLACE "{t}" SET "{c}"=bp_rename("{c}") {where}', (frm,)).rowcount if write
                 else conn.execute(f'SELECT COUNT(*) FROM "{t}" {where}', (frm,)).fetchone()[0])
            if n:
                hits[f"{t}.{c}"] = n
        out.append({"side": p["side"], "from": frm, "to": to, "rows": sum(hits.values()), "columns": hits})
    return out


def _account_jobs(account_id: int) -> list[dict]:
    return [j for j in job_admission.list_active() if j.get("account_id") == account_id]


def stop_jobs(account_id: int, why: str) -> int:
    """The Stop an operator's button sends: SIGINT, noted on the admission row, audited
    (run_watch reads the audit and records the run STOPPED, not crashed)."""
    n = 0
    for j in _account_jobs(account_id):
        pid = j.get("pid")
        if not pid:
            continue
        action = cpdb.begin_action("system", "system", "domain-rename.stop", why, str(pid),
                                   {"pid": pid, "job": j.get("job_name")}, None, account_id)
        try:
            os.kill(pid, 2)
            job_admission.note_stop(pid)
            cpdb.finish_action(action, "OK", f"SIGINT -> {pid}")
            n += 1
        except ProcessLookupError:
            cpdb.finish_action(action, "OK", f"{pid} had already exited")
    return n


def apply(account_id: int, *, dry_run: bool = False, stop: bool = False, by: str = "operator",
          wait: int = STOP_WAIT_SEC) -> dict:
    todo = sorted(plans(account_id, pending_only=True), key=lambda p: SIDES.index(p["side"]))
    if not todo:
        return {"ok": False, "detail": f"account {account_id} has no rename waiting"}
    from config import Settings
    st = Settings(account_id=account_id)
    path = st.db_path
    cfg = _configs(account_id)
    # Only ever from the names the account is configured with: a second apply would rename
    # the target's new dharan.gov.np addresses to old.mdharan.com.
    wrong = [p["side"] for p in todo if _norm((cfg.get(p["side"]) or {}).get("domain")) != p["from_domain"]]
    if wrong:
        return {"ok": False, "detail": f"{', '.join(wrong)} is no longer configured as the planned "
                                       "old name -- refusing to rewrite the ledger again"}
    if dry_run:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
        try:
            return {"ok": True, "dryRun": True, "ledger": path, "steps": _rewrite(conn, todo, write=False)}
        finally:
            conn.close()
    running = _busy(account_id, path)
    if running:
        if not stop:
            return {"ok": False, "detail": f"{', '.join(running)} running for account {account_id}; "
                                           "stop it first or pass --stop-jobs"}
        stop_jobs(account_id, "domain rename: the ledger is rewritten to the new addresses")
        # Quiet twice, 5 s apart: a stopped run's follow-on (repair, tally) starts the instant it leaves.
        deadline, quiet = time.monotonic() + wait, 0
        while quiet < 2 and time.monotonic() < deadline:
            time.sleep(5)
            quiet = 0 if _busy(account_id, path) else quiet + 1
        if quiet < 2:
            return {"ok": False, "detail": f"still running {wait}s after Stop: "
                                           f"{', '.join(_busy(account_id, path))}; nothing changed"}
    # Hold the account while the ledger is rewritten: verification and its repairs wait for it.
    held, why = job_admission.try_admit(account_id, "domain-rename", os.getpid())
    if not held:
        return {"ok": False, "detail": f"could not hold account {account_id}: {why}; nothing changed"}
    try:
        running = _busy(account_id, path)
        if running:
            return {"ok": False, "detail": f"{', '.join(running)} started meanwhile; nothing changed"}
        res = _commit(account_id, path, todo, cfg)
    finally:
        job_admission.release(account_id, "domain-rename")
    if res.get("ok"):
        if st.source_auth == "user":
            _signins_follow(st.user_token_dir, todo)
        action = cpdb.begin_action(by, "system", "domain-rename.apply", "primary-domain rename applied",
                                   f"account:{account_id}", res, None, account_id)
        cpdb.finish_action(action, "OK", " -> ".join(res["pair"]))
        res["finalRun"] = owe_final_run(account_id, path, by)
    domain_guard.forget_renames()
    if res.get("ok"):
        _close(account_id, ("watch-switched", "detected", "unsure", "people", "failed"), "the switch was applied")
        import admin_secrets
        try:
            admin_secrets.write_account_logins(account_id)      # Google's import signs in with the new addresses too
        except OSError:      # its own file is a convenience, as in save_teardown_login
            pass
    return res


def _signins_follow(where: str, todo: list[dict]) -> None:
    """Each person's own sign-in goes by their address, as the ledger now does."""
    import oauth_store
    for p in todo:
        for who in {*oauth_store.signed_in(where), *oauth_store.signed_in(where, oauth_store.REFUSED)}:
            if p["side"] == "source" and who.endswith("@" + p["from_domain"]):
                oauth_store.rename_user(where, who, f"{who.partition('@')[0]}@{p['to_domain']}")


# -- the last run (operator, 17 Dec 2026) --------------------------------------------------
# A recorded switch is the end of a migration: one final Delta of everything over the window since the
# last run, then nothing more. Owed by every apply (the sweep's or a person's), started by the API's
# sweep, which removes the mark once the Delta is admitted. Automatic repairs are paused at once, so no
# follow-on runs on the switched tenants after it (a Delta starts no follow-ons of its own: main.py).
FINAL_FILE = "final_run_owed-{aid}.json"      # per account: two accounts can share a ledger folder


def _final_path(db_path: str, account_id: int) -> str:
    return os.path.join(os.path.dirname(db_path), FINAL_FILE.format(aid=account_id))


def owe_final_run(account_id: int, db_path: str, by: str) -> dict:
    owed = {"accountId": account_id, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "by": by,
            "days": final_run_days(db_path, account_id)}
    try:
        import verification_repairs
        from db import MigrationDB
        d = MigrationDB(db_path)
        try:
            verification_repairs.pause(d)
        finally:
            d.close()
        owed["repairsPaused"] = True
    except Exception as exc:      # noqa: BLE001 - said in the incident; the Delta is still owed
        owed["repairsPaused"] = f"not paused: {exc!r}"[:200]
    import user_signin
    from config import Settings
    if user_signin.over(Settings(account_id=account_id)):
        return {**owed, "days": 0, "none": "nobody's sign-in to the old Workspace works any more"}
    with open(_final_path(db_path, account_id), "w", encoding="utf-8") as fh:
        json.dump(owed, fh)
    return owed


def final_run_days(db_path: str, account_id: int, now: datetime | None = None) -> int:
    """The Delta's window: back to the last run that read everyone's mail and calendar plus a day, 1 to 90. With no
    such run recorded, back to the ledger's newest item (7 when unknown) -- only then: a repair's or a check's row
    from yesterday says nothing about when the mail was last read (lesson 155)."""
    try:
        import run_watch
        last_run = run_watch.last_full_run(account_id)
        if last_run:
            return max(1, min(90, ((now or datetime.now(timezone.utc)) - last_run).days + 2))
    except Exception:      # noqa: BLE001 - no run history: the ledger says what it can
        pass
    try:
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30) as c:
            last = c.execute("SELECT MAX(timestamp) FROM audit_log").fetchone()[0]
        then = datetime.fromisoformat(last.replace("Z", "+00:00"))
        if then.tzinfo is None:
            then = then.replace(tzinfo=timezone.utc)
        return max(1, min(90, ((now or datetime.now(timezone.utc)) - then).days + 2))
    except Exception:      # noqa: BLE001
        return 7


def final_runs_owed() -> list[dict]:
    out = []
    with cpdb.ro() as c:      # an approved migration is closed: no final Delta into it
        rows = c.execute("SELECT DISTINCT t.account_id, t.db_path FROM tenant_configs t LEFT JOIN migration_lifecycle l "
                         "ON l.account_id = t.account_id WHERE COALESCE(t.db_path,'')<>'' AND l.approved_at IS NULL").fetchall()
    for aid, path in rows:
        f = _final_path(path, aid)
        if os.path.exists(f):
            try:
                out.append({**json.load(open(f, encoding="utf-8")), "accountId": aid, "dbPath": path})
            except (OSError, ValueError):
                out.append({"accountId": aid, "dbPath": path, "days": 7})
    return out


def final_run_started(owed: dict, ok: bool, detail: str) -> None:
    if ok:
        try:
            os.remove(_final_path(owed["dbPath"], owed["accountId"]))
        except FileNotFoundError:
            pass
    _incident(owed["accountId"], "final-run" if ok else "final-run-not-started",
              "After the domain switch: the final Delta " + ("started" if ok else "could not start yet"),
              f"{owed.get('days')} day(s) back, all services; automatic repairs paused: {owed.get('repairsPaused')}. "
              + str(detail)[:400] + ("" if ok else " -- retried next sweep."), "info" if ok else "warn")


def _busy(account_id: int, path: str) -> list[str]:
    """What else may write this account's ledger: an admitted job, or the API's repair thread
    (on no admission list; its open repair_runs row says it runs)."""
    out = [j["job_name"] for j in _account_jobs(account_id) if j.get("job_name") != "domain-rename"]
    try:
        with cpdb.ro(path) as c:
            if c.execute("SELECT 1 FROM repair_runs WHERE finished_at IS NULL LIMIT 1").fetchone():
                out.append("repair")
    except sqlite3.Error:      # no ledger, or one before repair_runs: nothing repairs it
        pass
    return out


def _commit(account_id: int, path: str, todo: list[dict], cfg: dict) -> dict:
    """Backup, rewrite, re-stamp, re-point the config, mark applied -- or nothing at all."""
    backup = f"{path}.pre-rename-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    conn = sqlite3.connect(path, timeout=60, isolation_level=None)
    configured = False
    try:
        conn.execute("PRAGMA busy_timeout=60000")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        dst = sqlite3.connect(backup)
        conn.backup(dst)
        dst.close()
        conn.execute("BEGIN IMMEDIATE")
        steps = _rewrite(conn, todo, write=True)      # source first: see SIDES
        new = {s: _norm((cfg.get(s) or {}).get("domain")) for s in SIDES}
        new.update({p["side"]: p["to_domain"] for p in todo})
        conn.execute("INSERT INTO ledger_pair (id, source_domain, target_domain, stamped_at) VALUES (1,?,?,?) "
                     "ON CONFLICT(id) DO UPDATE SET source_domain=excluded.source_domain, "
                     "target_domain=excluded.target_domain, stamped_at=excluded.stamped_at",
                     (new["source"], new["target"], datetime.now(timezone.utc).isoformat()))
        with cpdb.rw() as c:
            for p in todo:
                c.execute("UPDATE tenant_configs SET domain=?, admin_email=?, "
                          "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE account_id=? AND side=?",
                          (p["to_domain"], f"{p['admin_local']}@{p['to_domain']}" if cfg[p["side"]]["admin_email"] else
                           cfg[p["side"]]["admin_email"], account_id, p["side"]))
        configured = True
        conn.execute("COMMIT")
    except BaseException as exc:      # noqa: BLE001 - a Stop too: the ledger rolls back
        undone = conn.in_transaction
        if undone:
            conn.execute("ROLLBACK")
        if configured:
            with cpdb.rw() as c:
                for side, row in cfg.items():
                    c.execute("UPDATE tenant_configs SET domain=?, admin_email=? WHERE account_id=? AND side=?",
                              (row["domain"], row["admin_email"], account_id, side))
        # The ledger is as it was, so its copy is worth nothing: a switch that could not be applied was tried again every
        # ten minutes and left 734 of them, 8.3 GB (lesson 196).
        if undone or not configured:
            if os.path.exists(backup):
                os.remove(backup)
            backup = ""
        return {"ok": False, "detail": f"nothing changed: {exc}"[:500], "backup": backup}
    finally:
        conn.close()
    with cpdb.rw() as c:
        c.executemany("UPDATE domain_renames SET applied_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",
                      [(p["id"],) for p in todo])
    return {"ok": True, "ledger": path, "backup": backup, "steps": steps,
            "pair": [new["source"], new["target"]]}


# -- the automatic path ------------------------------------------------------------------
def _incident(account_id, step: str, title: str, summary: str, severity: str = "warn") -> None:
    import run_watch
    run_watch.open_incident(kind="domain_rename", title=title, summary=summary, account_id=account_id,
                            job_name="domain-rename", fingerprint=f"domain-rename:{account_id}:{step}",
                            severity=severity)


def _close(account_id, steps: tuple, reason: str) -> None:
    import run_watch
    with cpdb.ro() as c:
        ids = [r[0] for r in c.execute(f"SELECT id FROM incidents WHERE fingerprint IN ({','.join('?' * len(steps))}) "
                                       "AND status IN ('open','acknowledged')",
                                       [f"domain-rename:{account_id}:{s}" for s in steps])]
    for i in ids:
        run_watch.resolve(i, reason)


def auto_step(account_id: int, *, lookup=_lookup, baseline=None, apply_fn=None) -> dict:
    """One automatic look. Every planned side renamed: stop, apply, retake the source baseline, and
    owe the final Delta (apply does: owe_final_run). People still to be renamed: a notice that names them
    (the cutover checklist shows it), and the next look goes on. One side, or any
    unknown: an incident and nothing else. Both pending: nothing."""
    states = detect(account_id, lookup)
    got = {s["state"] for s in states.values()}
    said = "; ".join(f"{side}: {s['state']} ({s['detail']})" for side, s in states.items())
    if not states or got <= {"pending", "unreachable"}:
        # The box could not reach Google (dharan, 24-26 Nov 2026: "Unable to find the server at
        # oauth2.googleapis.com", "timed out" -- three incidents, nothing renamed): look again next sweep. Every
        # side read as still pending is the evidence that closes an earlier "unsure".
        if got == {"pending"}:
            _close(account_id, ("unsure", "people"), "a later look read every side as still pending: no rename has happened")
        return {"state": "pending" if "unreachable" not in got else "unreachable", "sides": states}
    if "moving" in got and got <= {"moving", "renamed"}:
        _incident(account_id, "people", "Domain switch: some people still have their old address", " ".join(
            f"In the {'old' if side == 'source' else 'new'} Workspace: {s['detail']}. Give each of them their address on "
            f"{s['to']} there (admin.google.com, Directory, Users)." for side, s in states.items() if s["state"] == "moving")
            + " Bitport then goes on by itself.")
        return {"state": "waiting", "sides": states}
    if got != {"renamed"}:
        _incident(account_id, "unsure", "Domain rename seen on one side only, or not readable",
                  f"Nothing was changed. {said}")
        return {"state": "waiting", "sides": states}
    _incident(account_id, "detected", "Domain switch complete in Google: the "
              + " and the ".join({"source": "old", "target": "new"}[s] for s in states) + " Workspace",
              f"Stopping the account's jobs and rewriting its ledger. {said}", "info")
    res = (apply_fn or apply)(account_id, stop=True, by="automatic")
    if not res.get("ok"):
        _incident(account_id, "failed", "Domain rename could not be applied",
                  f"{res.get('detail')} (backup: {res.get('backup') or 'none taken'})", "error")
        return {"state": "failed", "sides": states, "apply": res}
    _incident(account_id, "applied", "Domain rename applied",
              f"Ledger now {' -> '.join(res.get('pair') or [])}; backup {res.get('backup')}; "
              + ", ".join(f"{s['side']} {s['from']} -> {s['to']}: {s['rows']} row(s)" for s in res["steps"]),
              "info")
    try:
        if baseline:
            baseline(account_id)
    except Exception as exc:      # noqa: BLE001 - the guard keeps the old baseline; say so
        _incident(account_id, "baseline", "Source baseline not retaken after the rename", repr(exc)[:300])
    return {"state": "applied", "sides": states, "apply": res}


# -- CLI ---------------------------------------------------------------------------------
def _pair(text: str) -> tuple[str, str]:
    frm, sep, to = (text or "").partition(":")
    if not sep:
        raise argparse.ArgumentTypeError("FROM:TO")
    return frm, to


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", choices=("plan", "status", "detect", "apply", "watch"))
    ap.add_argument("--account-id", type=int, required=True)
    ap.add_argument("--source", type=_pair)
    ap.add_argument("--target", type=_pair)
    ap.add_argument("--by", default=os.getenv("USER") or "operator")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--stop-jobs", action="store_true")
    a = ap.parse_args(argv)
    if a.command == "plan":
        got = {s: v for s, v in (("source", a.source), ("target", a.target)) if v}
        if not got:
            ap.error("plan needs --source and/or --target FROM:TO")
        out = {"planned": plan(a.account_id, got, a.by)}
        try:
            out["detect"] = detect(a.account_id)     # reads each tenant's id while it is still pending
        except Exception as exc:      # noqa: BLE001 - recorded either way
            out["detect"] = repr(exc)
    elif a.command == "status":
        out = {"plans": plans(a.account_id)}
    elif a.command == "detect":
        out = detect(a.account_id)
    elif a.command == "watch":
        out = watch(a.account_id)
    else:
        out = apply(a.account_id, dry_run=a.dry_run, stop=a.stop_jobs, by=a.by)
    print(json.dumps(out, indent=2, default=str))
    return 0 if not isinstance(out, dict) or out.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
