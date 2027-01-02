#!/usr/bin/env python3
"""
readiness.py -- is this tenant ready for a migration, or for a seed? Asked of Google,
as the right person, for each thing a run will do; never inferred from what setup said.

Setup's own "ok" was wrong twice in one day: it verified delegation as the PREVIOUS
tenant's admin (gorkhatweed.com read "18/18 scopes live" on a key it refuses), and a
source whose subscription had lapsed still minted tokens while Drive answered 401.

Checks, per side and purpose:
  configured   a domain and an admin ON that domain (asking as anyone else proves nothing)
  key          the key file the run will use, its project and client
  delegation   every scope the run requests mints a token, as that admin
  read-only    (migrate, source) every write scope the seeder holds is REFUSED to this key
  services     one real read per service the run uses -- a token is not a working service
  sandbox      (seed) the domain is declared a sandbox
  ledger       (migrate) the account's ledger is this pair's, or will be archived for it

A check that could not be made is `None` and the tenant is NOT ready: unknown is never
a pass (the same rule as benchmarks.py and the one-to-one check).

    python readiness.py --account-id 3 --side source --purpose migrate [--json]
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys

import domain_guard
from verification_reads import no_service, status_of

G = "https://www.googleapis.com/auth/"

# One read per service, and the scopes that allow it (first one the run requests wins).
_SERVICE_CALLS = [
    ("Directory", ("admin.directory.user.readonly", "admin.directory.user"),
     "admin", "directory_v1",
     lambda s, domain, who: s.users().list(domain=domain, maxResults=5, fields="users(primaryEmail)").execute()),
    ("Drive", ("drive.readonly", "drive"), "drive", "v3",
     lambda s, domain, who: s.about().get(fields="user(emailAddress)").execute()),
    ("Gmail", ("gmail.readonly", "gmail.modify", "gmail.metadata"), "gmail", "v1",
     lambda s, domain, who: s.users().getProfile(userId="me").execute()),
    ("Calendar", ("calendar.readonly", "calendar"), "calendar", "v3",
     lambda s, domain, who: s.calendarList().list(maxResults=1).execute()),
    ("Contacts", ("contacts.readonly", "contacts"), "people", "v1",
     lambda s, domain, who: s.people().connections().list(
         resourceName="people/me", pageSize=1, personFields="names").execute()),
    ("Tasks", ("tasks.readonly", "tasks"), "tasks", "v1",
     lambda s, domain, who: s.tasklists().list(maxResults=1).execute()),
]


# A document's own API, asked for one that does not exist: "not found" is the answer of a service that is on.
_DOCUMENT_CALLS = {
    "Docs": ("docs", lambda s, who: s.documents().get(documentId="bitport").execute()),
    "Sheets": ("sheets", lambda s, who: s.spreadsheets().get(spreadsheetId="bitport").execute()),
    "Slides": ("slides", lambda s, who: s.presentations().get(presentationId="bitport").execute()),
    "Forms": ("forms", lambda s, who: s.forms().get(formId="bitport").execute()),
}


def _row(name: str, ok: bool | None, detail: str = "") -> dict:
    return {"name": name, "ok": ok, "detail": detail}


def _switched_off(said: str) -> str:
    """The page that switches a service on, from Google's own refusal; "" when that is not what it said."""
    if not any(w in said for w in ("has not been used in project", "SERVICE_DISABLED", "accessNotConfigured")):
        return ""
    page = re.search(r"https://console\.\S+", said)
    return page.group() if page else "https://console.cloud.google.com/apis/library"


def _anybody(name: str, people: list[str], ask) -> dict:
    """Does somebody of the old Workspace still have this service? `ask(who)` raises what Google says. None of five having it is
    no reason to refuse a run (`none`): what Google still gives out goes on being migrated, each person's own account is asked
    again, and what is gone is said once (lessons 315, 316, 325)."""
    said, none, unsure = "", 0, False
    for who in people[:5]:
        try:
            ask(who)
            return _row(f"service: {name}", True, "answers")
        except Exception as exc:      # noqa: BLE001 - Google's answer IS the result
            said, lacks = str(exc), no_service(exc)
        none, unsure = none + lacks, unsure or not (lacks or "invalid_grant" in said)      # an account nobody can use says nothing
        if page := _switched_off(said):
            return _row(f"service: {name}", False, f"Google {name} is switched off in the Google Cloud project the sign-in "
                                                   f"file comes from. Open {page} and press Enable, then try again in a few minutes")
        if name in _DOCUMENT_CALLS and re.search(r"HttpError 40[04]", said):
            return _row(f"service: {name}", True, "answers")
    if none and not unsure:
        whom = f"any of the {none} people who were asked" if none > 1 else "the one person who was asked"
        return {**_row(f"service: {name}", None, f"Google gives out no {name} for {whom}: no licence in the old Workspace, it is "
                       "switched off for them, or the subscription there has ended or was suspended"), "none": True}
    return _row(f"service: {name}", None, "could not check: " + said[:160])


def app_services(settings, people: list[str], auth=None) -> list[dict]:
    """Adminless: is each Google service switched on in the sign-in app's own Cloud project? Setup sees to that in the
    projects it makes; this one somebody at the client made by hand, and a forgotten service fails for everybody, hours into
    the run (lesson 234). Asked as somebody who signed in. What is wrong with that person only (no Calendar, a sign-in taken
    back) says nothing about the project, so the next one is asked, five at most. None of them having it is no reason to refuse
    a run, but the page says it (`none`) before the start: the old Workspace may no longer be paid for (lesson 315)."""
    from concurrent.futures import ThreadPoolExecutor
    if not people:
        return []
    if auth is None:
        from auth import AuthManager
        auth = AuthManager(settings)
    asks = [(name, api, lambda s, who, call=call: call(s, "", who)) for name, _, api, _, call in _SERVICE_CALLS[1:]]
    asks += [(name, api, call) for name, (api, call) in _DOCUMENT_CALLS.items()]
    asks.append(("Groups", "cloudidentity", lambda s, who: s.groups().memberships().searchDirectGroups(      # as groups_engine
        parent="groups/-", query=f"member_key_id == '{who}'").execute()))

    with ThreadPoolExecutor(max_workers=len(asks)) as pool:
        return list(pool.map(lambda ask: _anybody(ask[0], people, lambda who: ask[2](auth.api("source", ask[1], who), who)), asks))


def _plain(exc: Exception) -> tuple[bool | None, str]:
    """(False, why) for a refusal Google meant; (None, why) for anything else -- a
    timeout is not evidence the tenant is unready, and must not stop a run."""
    msg = str(exc)
    if "unauthorized_client" in msg:
        return False, "not delegated to this key"
    if no_service(exc) or "notACalendarUser" in msg:
        return False, ("its administrator has none: no licence there, it is switched off for them, or the Workspace's subscription "
                       "has ended")
    if "returned 401" in msg or "HttpError 401" in msg:
        return False, "refused (401): " + msg[-160:]
    if "invalid_grant" in msg:
        return False, "Google refused the admin (deleted, suspended, or not in this domain)"
    if status_of(exc) == 403 or "returned 403" in msg:
        return False, "refused (403): " + msg[-160:]
    return None, "could not check: " + msg[:160]


def _creds(key: str, scopes: list[str], subject: str):
    from google.oauth2 import service_account
    return service_account.Credentials.from_service_account_file(key, scopes=scopes).with_subject(subject)


def _seed_key(settings) -> str | None:
    import separate_credentials
    return separate_credentials.seed_key_path(settings)


def _optional_scopes(settings, side: str) -> set:
    """Every scope that only some optional pass adds on this side."""
    import fidelity
    out: set = set()
    for flag in fidelity.OPTIONAL:
        try:
            out |= set(fidelity.extra_scopes(settings, flag)[side])
        except Exception:      # noqa: BLE001 - a stand-in settings object: nothing is optional
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
    return out


def check(settings, side: str, purpose: str, *, gate: bool = False) -> dict:
    """Every check for one side and purpose. `gate` leaves out what a run already gates
    on its own (delegation: main._gate_on_delegation re-grants or drops passes)."""
    import verify_scopes
    rows: list[dict] = []
    domain = (getattr(settings, f"{side}_domain", "") or "").strip().lower()
    admin = (getattr(settings, f"{side}_admin", "") or "").strip()

    if side == "source" and purpose == "migrate" and getattr(settings, "source_auth", "admin") == "user":
        # Adminless: no admin and no key on the source; each person's own sign-in is what reads it.
        import user_signin
        if not domain:
            rows.append(_row("configured", False, "no source domain set up"))
            return _done(side, purpose, domain, admin, rows)
        rows.append(_row("configured", True, f"{domain}, no admin: each person signs in"))
        got = {who: bad for who, (bad, _) in user_signin.tried(settings).items() if who.rpartition("@")[2] == domain}
        works = [who for who, bad in got.items() if bad == ""]
        again = [who for who, bad in got.items() if bad]
        said = f"{len(works)} of {len(got)} signed in and working" if got else "nobody has signed in yet: send each person their link"
        if again:
            said += f". Google no longer accepts the sign-in of {', '.join(again[:6])}{' ...' if len(again) > 6 else ''}: send their link again"
        rows.append(_row("sign-ins", bool(works) or (None if None in got.values() else False), said))
        for r in app_services(settings, works):
            # Groups are asked for as an extra at the sign-in too: without them they stay behind, the rest goes on.
            rows.append({**r, "ok": None} if r["name"] == "service: Groups" and r["ok"] is False else r)
        return _done(side, purpose, domain, admin, rows)

    # configured
    if not domain or not admin:
        rows.append(_row("configured", False, f"no {side} domain or admin set up"))
        return _done(side, purpose, domain, admin, rows)
    if admin.rsplit("@", 1)[-1].lower() != domain:
        rows.append(_row("configured", False,
                         f"the admin {admin} is not on {domain}; checks would ask the wrong tenant"))
        return _done(side, purpose, domain, admin, rows)
    rows.append(_row("configured", True, f"{domain}, admin {admin}"))

    # key
    seed = purpose == "seed"
    key = _seed_key(settings) if seed else getattr(settings, f"{side}_sa_key", "")
    if not key or not os.path.isfile(key):
        rows.append(_row("key", False, "no seed key for this source" if seed
                         else f"no key file at {key or '(none)'}"))
        return _done(side, purpose, domain, admin, rows)
    try:
        with open(key, encoding="utf-8") as fh:
            k = json.load(fh)
        rows.append(_row("key", True, f"project {k.get('project_id')}, client {k.get('client_id')}"))
    except (OSError, ValueError) as exc:
        rows.append(_row("key", False, f"unreadable: {exc}"))
        return _done(side, purpose, domain, admin, rows)
    rows.append(_own_project(k.get("project_id"), domain, getattr(settings, "account_id", None)))

    # delegation
    if seed:
        import separate_credentials
        want = separate_credentials.seed_scopes()
    elif side == "source":
        want = verify_scopes.migrate_source_scopes(settings)
    else:
        want = verify_scopes.required_scopes(settings, "target")
    if not gate:
        ok, why = verify_scopes.probe_scope(key, admin, want)
        if ok:
            rows.append(_row("delegation", True, f"all {len(want)} scopes mint as {admin}"))
        elif why == "not delegated" or "subject rejected" in why:
            missing = [s for s in want if not verify_scopes.probe_scope(key, admin, s)[0]]
            names = [s.rsplit("/", 1)[-1] for s in missing]
            # A scope only an optional pass asks for switches that pass off at run time
            # (fidelity.drop_ungranted): a note, never "not ready".
            optional = set() if seed else _optional_scopes(settings, side)
            ok_ = bool(missing) and set(missing) <= optional
            rows.append(_row("delegation", True if ok_ else False,
                             (f"{len(missing)} optional scope(s) not granted, those passes switch off: "
                              if ok_ else f"{len(missing)} of {len(want)} scopes do not mint as {admin}: ")
                             + ", ".join(names[:12]) + (" ..." if len(names) > 12 else "")))
        else:
            rows.append(_row("delegation", None, f"could not ask Google: {why}"))

    # read-only (a migration's source)
    if side == "source" and not seed:
        try:
            import separate_credentials
            strict = getattr(settings, "source_read_only", False)
            # A government source is read-only by Google's own refusal, Drive included:
            # its key must not be able to write ANYTHING, not just what the seeder writes.
            from config import DRIVE_WRITE_SCOPE
            writes = sorted((set(separate_credentials.seed_scopes())
                             | ({DRIVE_WRITE_SCOPE} if strict else set())) - set(want))
            answers = {s.rsplit("/", 1)[-1]: verify_scopes.probe_scope(key, admin, s) for s in writes}
            holds = [s for s, (ok, _why) in answers.items() if ok]
            # A probe that timed out is not Google's refusal (lesson 175).
            unasked = [s for s, (ok, why) in answers.items() if not ok and why != "not delegated"
                       and not why.startswith(("access_denied", "subject rejected"))]
            if unasked and not holds:
                raise RuntimeError(f"Google did not answer for {', '.join(unasked[:4])}: "
                                   + answers[unasked[0]][1])
            rows.append(_row("read-only", not holds,
                             (f"all {len(writes)} write scopes refused by Google, Drive included"
                              if strict else f"all {len(writes)} seed write scopes refused"
                              + ("; Drive may copy (exact copies are on: Bitport's own guard "
                                 "allows only a copy into its holding drive)"
                                 if domain_guard.is_government(domain) else ""))
                             if not holds
                             else "this key can still WRITE to the source: " + ", ".join(holds)))
        except Exception as exc:      # noqa: BLE001 - unknown, so not ready
            rows.append(_row("read-only", None, f"could not check: {exc}"))

    # services
    try:
        from googleapiclient.discovery import build
    except Exception as exc:      # noqa: BLE001
        rows.append(_row("services", None, f"could not load the Google client: {exc}"))
        build = None
    if build is not None:
        wanted, emails = {s.rsplit("/", 1)[-1] for s in want}, []
        for name, scopes, api, version, call in _SERVICE_CALLS:
            scope = next((s for s in scopes if s in wanted), None)
            if scope is None:
                continue                      # the run does not use this service
            if seed and name not in ("Directory", "Drive"):
                continue

            def ask(who, scope=scope, api=api, version=version, call=call):
                return call(build(api, version, credentials=_creds(key, [G + scope], who), cache_discovery=False), domain, who)
            try:
                out = ask(admin)
                detail = ""
                if name == "Directory":
                    emails = [u["primaryEmail"] for u in out.get("users", [])]
                    if not emails or any(not e.lower().endswith("@" + domain) for e in emails):
                        rows.append(_row(f"service: {name}", False,
                                         f"listed no users of {domain}: {emails[:3]}"))
                        continue
                    detail = f"lists users of {domain}"
                rows.append(_row(f"service: {name}", True, detail or "answers"))
            except Exception as exc:      # noqa: BLE001 - the failure IS the result
                # Gone from the old Workspace for its administrator, or for everybody: others there are asked (lesson 325).
                rows.append(_anybody(name, [admin, *(e for e in emails if e.lower() != admin.lower())], ask)
                            if side == "source" and not seed and no_service(exc) else _row(f"service: {name}", *_plain(exc)))

    # sandbox (seed)
    if seed:
        try:
            prot = domain_guard.is_protected(domain)
            rows.append(_row("sandbox", not prot, "declared a sandbox" if not prot
                             else f"{domain} is protected; declare it a sandbox before seeding"))
        except Exception as exc:      # noqa: BLE001
            rows.append(_row("sandbox", None, f"could not check: {exc}"))

    # ledger (migrate)
    if not seed and not gate:
        rows.append(_ledger_row(settings))
    return _done(side, purpose, domain, admin, rows)


def gate(settings) -> None:
    """Before a migration writes anything: both sides, every check a run does not already
    gate on its own. A definite failure stops the run (exit 2) and names it; a check that
    could not be made is logged and the run goes on -- a blip must not cost a start."""
    if getattr(settings, "dry_run", False) or os.environ.get("BITPORT_READINESS_GATE", "1") == "0":
        return
    fails: dict[tuple[str, str], list[str]] = {}      # read by whoever runs the migration too (run_watch.not_ready)
    for side in ("source", "target"):
        out = check(settings, side, "migrate", gate=True)
        for r in out["checks"]:
            if r["ok"] is False:
                where = f"the {'old' if side == 'source' else 'new'} Workspace, {out['domain'] or 'not set up'}"
                fails.setdefault((where, r["detail"]), []).append(r["name"].removeprefix("service: "))
            elif r["ok"] is None:
                print(f"READINESS: {side} {r['name']} " + (f"is not there. {r['detail']}" if r.get("none") else
                                                           f"could not be checked ({r['detail']})") + "; running anyway", flush=True)
    if fails:
        print("NOT READY: " + "; ".join(f"{where}: {', '.join(names)}: {why}" for (where, why), names in fails.items()), flush=True)
        raise SystemExit(2)
    print("READINESS: both tenants ready for this migration", flush=True)


def _own_project(project: str | None, domain: str, account_id: int | None = None) -> dict:
    """A Cloud project serves one domain. Live: gorkhatweed.com sat on wsmig-src-50758,
    made for source.sarafgloabalexim.com -- one project's delegation cannot be told apart
    per tenant, and tearing one pair down would take the other's key with it."""
    import control_plane_db as cpdb
    others = set()
    try:
        with cpdb.ro() as c:
            for r in c.execute("SELECT account_id, domain, sa_key_path FROM tenant_configs "
                               "WHERE domain != '' AND sa_key_path != ''"):
                # The other side of this same migration may share it: one pair, torn down together (dharan.gov.np ->
                # new.mdharan.com, 23 Nov 2026: dharan's admin cannot use Google Cloud without 2SV, so its key lives in
                # the target's project). Another account on the project still fails.
                if account_id is not None and r["account_id"] == account_id:
                    continue
                try:
                    with open(r["sa_key_path"], encoding="utf-8") as fh:
                        if json.load(fh).get("project_id") == project and r["domain"].lower() != domain:
                            others.add(r["domain"].lower())
                except (OSError, ValueError):
                    continue
    except Exception as exc:      # noqa: BLE001 - unknown, so not ready
        return _row("own project", None, f"could not check: {exc}")
    return _row("own project", not others,
                f"{project} serves only {domain}" if not others
                else f"{project} is also on file for {', '.join(sorted(others))}; set this side up "
                     f"again so it gets a project of its own")


def _ledger_row(settings) -> dict:
    import sqlite3

    import db as ledger
    path = getattr(settings, "db_path", "")
    pair = ((settings.source_domain or "").lower(), (settings.target_domain or "").lower())
    if not path or not os.path.exists(path):
        return _row("ledger", True, "none yet; the first run starts one for this pair")
    try:
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as c:
            had = ledger._ledger_pair_of(c)
    except sqlite3.Error as exc:
        return _row("ledger", None, f"could not read: {exc}")
    if had is None or (had[0] == pair[0] and had[1] in (None, pair[1])):
        return _row("ledger", True, "this pair's")
    return _row("ledger", True, f"belongs to {had[0]} -> {had[1] or '?'}; the next run archives "
                                f"it and starts fresh")


def _done(side, purpose, domain, admin, rows) -> dict:
    return {"side": side, "purpose": purpose, "domain": domain, "admin": admin,
            "ready": bool(rows) and all(r["ok"] is True for r in rows), "checks": rows}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--account-id", type=int)
    ap.add_argument("--side", choices=("source", "target"), required=True)
    ap.add_argument("--purpose", choices=("migrate", "seed"), default="migrate")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    from config import Settings
    st = Settings(account_id=a.account_id) if a.account_id is not None else Settings()
    out = check(st, a.side, a.purpose)
    if a.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"{out['side']} {out['domain'] or '?'} for {out['purpose']}: "
              f"{'READY' if out['ready'] else 'NOT READY'}")
        for r in out["checks"]:
            mark = {True: "ok  ", False: "FAIL", None: "??  "}[r["ok"]]
            print(f"  {mark} {r['name']:20} {r['detail']}")
    return 0 if out["ready"] else 1


if __name__ == "__main__":
    sys.exit(main())
