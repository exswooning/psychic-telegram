"""
tenant_verify.py
================
The one-to-one check for the TENANT, beside verify_sample's check for each user.

verify_sample opens each user's own items on both sides. What belongs to the tenant
rather than to any one user was checked nowhere: whether every source user has an
account on the target, the groups and who is in them, the shared drives -- their members
and every item in them -- and the rooms. This opens both tenants and compares each of
those one by one, then folds in the per-user verdicts, so "is this tenant 1:1" has one
answer. Writes nothing to either tenant.

Rules, the same as the per-user check's: a section nobody could check is INCOMPLETE,
never IDENTICAL; a user the per-user check never looked at keeps the tenant INCOMPLETE;
a deliberate, recorded skip is not a difference; what exists only on the target (its own
admin, groups it already had) is listed, not counted against the source.

    python tenant_verify.py --account-id 5
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

log = logging.getLogger("tenant_verify")
import user_signin
from pagination import next_page_token

RANK = {"IDENTICAL": 1, "INCOMPLETE": 2, "DIFFERENCES": 3}
KEEP = 200          # differences kept per section; the count is always the real one
ROOM_KEYS = ("resourceName", "resourceType", "capacity", "buildingId", "floorName",
             "floorSection", "resourceCategory")


def _section(compared: int, diffs: list[dict], notes: list[str] | None = None,
             error: str | None = None) -> dict:
    status = "INCOMPLETE" if error else ("DIFFERENCES" if diffs else "IDENTICAL")
    return {"status": status, "compared": compared,
            "matched": max(0, compared - len({d["item"] for d in diffs})),
            "differenceCount": len(diffs), "differences": diffs[:KEEP],
            "notes": notes or [], "error": error}


def _pages(call, key: str) -> list[dict]:
    out, token, seen = [], None, set()
    while True:
        resp = call(token).execute()
        token = next_page_token(resp, token, seen, f"Tenant {key} inventory")
        out += resp.get(key, [])
        if not token:
            return out


class TenantCheck:
    def __init__(self, auth, db, settings, retry=lambda f: f):
        self.auth, self.db, self.settings, self.retry = auth, db, settings, retry

    def _x(self, fn):
        return self.retry(fn)()

    def _adminless(self) -> bool:
        return getattr(self.settings, "source_auth", "admin") == "user"

    # -- users ----------------------------------------------------------------
    def _users(self, tenant: str) -> dict[str, dict]:
        import user_profiles
        if tenant == "source" and self._adminless():      # everybody it can be asked about, each by their own sign-in
            import oauth_store
            return {who: {"primaryEmail": who} for who in oauth_store.signed_in(self.settings.user_token_dir)}
        d = self.auth.directory(tenant)
        rows = self._x(lambda: _pages(lambda t: d.users().list(
            customer="my_customer", maxResults=500, pageToken=t,
            projection="full", viewType="admin_view",
            fields="nextPageToken,users(" + user_profiles.READ_FIELDS + ",suspended)"), "users"))
        return {u["primaryEmail"].lower(): u for u in rows}

    def users(self) -> dict:
        src, tgt = self._users("source"), self._users("target")
        pairs = {r["source_email"].lower(): r for r in self.db.all_identities()
                 if r["entity_type"] in ("user", "left")}
        mapping = {email: (r["target_email"] or "").lower() for email, r in pairs.items()}
        diffs = []
        for email, u in sorted(src.items()):
            r = pairs.get(email)
            if r is None:
                diffs.append({"item": email, "diffs": ["not paired with a target account"]})
                continue
            if r["entity_type"] == "left":      # said once, when they left (people_left)
                continue
            t = tgt.get((r["target_email"] or "").lower())
            if t is None:
                diffs.append({"item": email, "diffs": [f"no account on the target ({r['target_email']})"]})
                continue
            d = []
            if r["status"] != "DONE":
                d.append(f"not migrated yet ({r['status']})")
            if not self._adminless():
                import user_profiles
                wanted = user_profiles.profile_body(u, t["primaryEmail"], mapping)
                theirs = user_profiles.changed_there(self.db, email, t)      # changed in the new Workspace: it stays
                d += [f"Directory profile differs: {field}" for field in user_profiles.differences(wanted, t) if field not in theirs]
            if bool(u.get("suspended")) != bool(t.get("suspended")):
                d.append(f"suspended {bool(u.get('suspended'))} -> {bool(t.get('suspended'))}")
            if d:
                diffs.append({"item": email, "diffs": d})
        mine = {(r["target_email"] or "").lower() for r in pairs.values()}
        only = sorted(set(tgt) - mine)
        notes = [f"{len(only)} account(s) only on the target: " + ", ".join(only[:10])] if only else []
        notes.append("The old Workspace has no administrator to ask: only who signed in is counted, no profile is compared, and "
                     "meeting rooms are neither migrated nor compared." if self._adminless() else
                     "Profile scope covers supported writable metadata. Photos, aliases, custom schemas, OU/security controls require separate checks; this is not a complete account-fidelity certificate.")
        return _section(len(src), diffs, notes)

    # -- groups ---------------------------------------------------------------
    def groups(self) -> dict:
        """In the words of the list before a domain switch, which shows them (cutover.groups)."""
        import groups_engine
        gm = groups_engine.GroupMigrator(self.auth, self.db, self.settings)
        src = self._x(lambda: gm.read_groups("source"))
        tgt = {(g.get("email") or "").lower(): g for g in self._x(lambda: gm.read_groups("target"))}
        diffs, unmapped, mapped = [], 0, set()

        def some(what: str, names) -> list[str]:
            names = sorted(names)
            return [f"{what}: {', '.join(names[:20])}{f' and {len(names) - 20} more' if len(names) > 20 else ''}"] if names else []
        for g in src:
            email = (g.get("email") or "").lower()
            te = (self.db.get_target_id(groups_engine.LEDGER_USER, email, "group")
                  or gm.target_email(email)).lower()
            mapped.add(te)
            t = tgt.get(te)
            if t is None:
                diffs.append({"item": email, "diffs": [f"not in the new Workspace ({te})"]})
                continue
            want, left_out = {}, []
            for m in self._x(lambda e=email: gm.read_members("source", e)):
                to = gm._member_target(m)
                if to:
                    want[to.lower()] = m.get("role", "MEMBER")
                else:
                    left_out.append(m.get("email") or ("everyone in the organisation" if m.get("type") == "CUSTOMER" else
                                                       m.get("id") or "someone without an address"))
            unmapped += len(left_out)
            have = {(m.get("email") or "").lower(): m.get("role", "MEMBER")
                    for m in self._x(lambda e=te: gm.read_members("target", e))}
            d = (some("missing in the new one", set(want) - set(have))
                 + some("not migrated, to add by hand", left_out)
                 + some("only in the new one", set(have) - set(want))
                 + some("another role in the new one", (f"{m} ({r.lower()}, now {have[m].lower()})" for m, r in want.items()
                                                        if have.get(m, r) != r))
                 + [f"another {k} in the new one" for k in ("name", "description") if (g.get(k) or "") != (t.get(k) or "")])
            if d:
                diffs.append({"item": email, "diffs": d})
        notes = []
        if unmapped:
            notes.append(f"{unmapped} member(s) with no target identity left out, as recorded")
        only = sorted(set(tgt) - mapped)
        if only:
            notes.append(f"{len(only)} group(s) only on the target: " + ", ".join(only[:10]))
        return _section(len(src), diffs, notes)

    # -- shared drives --------------------------------------------------------
    def _drive_items(self, svc, drive_id: str) -> dict[str, dict]:
        rows = self._x(lambda: _pages(lambda t: svc.files().list(
            q="trashed = false", corpora="drive", driveId=drive_id,
            includeItemsFromAllDrives=True, supportsAllDrives=True, pageSize=1000, pageToken=t,
            fields="nextPageToken,files(id,name,mimeType,md5Checksum,parents,shortcutDetails,inheritedPermissionsDisabled,"
                   "description,copyRequiresWriterPermission,downloadRestrictions(itemDownloadRestriction),contentRestrictions)"),      # a star and a colour are each reader's own
            "files"))
        return {f["id"]: f for f in rows}

    def shared_drives(self) -> dict:
        import shared_drives
        from drive_engine import closed_file, setting_diffs
        s = self.settings
        tsvc = self.auth.target_drive(s.target_admin)
        drives = self._x(lambda: [(sd, d) for sd in shared_drives.migrators(self.auth, self.db, s)
                                  for d in sd.list_source_drives(all_drives=True)])
        diffs, notes, items, ledgers = [], [], 0, {}
        for sd, drv in drives:
            sid, name = drv["id"], drv.get("name") or drv["id"]
            label, key = f"{name} ({sid})", sd._key(sid)
            tid = self.db.get_target_id(key, sid, "shared_drive")
            if not tid:
                diffs.append({"item": label, "diffs": ["not migrated: no drive on the target"]})
                continue
            d = []
            try:
                t = self._x(lambda: tsvc.drives().get(driveId=tid, useDomainAdminAccess=True,
                                                      fields="id,name,restrictions").execute())
            except Exception as exc:      # noqa: BLE001 - gone, or unreadable: say which
                diffs.append({"item": label, "diffs": [f"target drive {tid} unreadable: {str(exc)[:160]}"]})
                continue
            if t.get("name") != drv.get("name"):
                d.append(f"name {drv.get('name')!r} -> {t.get('name')!r}")
            if key not in ledgers:
                ledgers[key] = (self.db.mapped_ids(key, ("file", "folder", "shortcut")),
                                {r[0] for r in self.db.conn.execute(
                                    "SELECT item_id FROM audit_log WHERE source_user=? AND status LIKE 'SKIPPED%'", (key,))})
            mapping, skipped = ledgers[key]
            d += [f"restriction missing: {k}" for k, v in (drv.get("restrictions") or {}).items()
                  if shared_drives.closes(v) and v != (t.get("restrictions") or {}).get(k)]
            members = self._x(lambda: sd._members(sid))
            def grant_key(permission, source=False):
                kind = permission.get("type")
                value = permission.get("emailAddress") or permission.get("domain") or ""
                if source and kind in ("user", "group"):
                    value = (self.db.resolve_identity(value)
                        or self.db.target_for_source_id(value.lower(), ("group",)) or value)
                if source and kind == "domain" and value.lower() == s.source_domain.lower():
                    value = s.target_domain
                return kind, value.lower()
            want = {grant_key(p, True): p.get("role") for p in members}
            there = self._x(lambda: sd._members(tid, tsvc))
            have = {grant_key(p): p.get("role") for p in there}
            # The target admin made the drive, so Google made it an organizer, whatever it was in the old one.
            own = ("user", (s.target_admin or "").lower())
            left_out = {m for m in want if m not in have and f"{sid}:{m[1]}" in skipped}
            if left_out:
                notes.append(f"{label}: {len(left_out)} member(s) with no account there left out, as recorded")
            d += [f"member missing: {m} ({r})" for m, r in sorted(want.items()) if m not in have and m not in left_out]
            d += [f"member {m}: role {r} -> {have[m]}" for m, r in sorted(want.items())
                  if m in have and have[m] != r and (m, have[m]) != (own, "organizer")]
            d += [f"member on the target only: {m}" for m in sorted(set(have) - set(want)) if m != own]
            # A member reads it (domain-admin access cannot list a drive's files). Picked
            # here, not by sd.reader_for, which records a skip in the ledger: a check writes nothing.
            # The new one too: Bitport's own account leaves it at the approval.
            reader, looker = next(iter(sd.readers(members)), None), shared_drives.new_reader(self.db, s, there)
            if reader is None or looker is None:
                notes.append(f"{label}: no member can read its items, so they were not compared")
            else:
                src_items = self._drive_items(self.auth.source_drive(reader), sid)
                tgt_items = self._drive_items(self.auth.target_drive(looker), tid)
                items += len(src_items)
                closed = self.db.mapped_ids(key, ("limited_folder",))      # Bitport's own, for single files with limited access
                placed = set(closed.values())
                for fid, f in src_items.items():
                    if fid in skipped:
                        continue
                    to = mapping.get(fid)
                    if not to:
                        d.append(f"{f.get('name')}: never copied")
                    elif to not in tgt_items:
                        d.append(f"{f.get('name')}: copied, now missing on the target")
                    else:
                        placed.add(to)
                        g = tgt_items[to]
                        if g.get("name") != f.get("name"):
                            d.append(f"{f.get('name')}: renamed {g.get('name')!r}")
                        expected_parents = {tid if parent == sid else mapping.get(parent)
                                            for parent in f.get("parents", [])}
                        if closed_file(f):
                            expected_parents = {closed.get(p, p) for p in expected_parents}
                        if None in expected_parents or expected_parents != set(g.get("parents", [])):
                            d.append(f"{f.get('name')}: mapped parent folders differ")
                        if f.get("mimeType") != g.get("mimeType"):
                            d.append(f"{f.get('name')}: file type differs")
                        if f.get("md5Checksum") and f["md5Checksum"] != g.get("md5Checksum"):
                            d.append(f"{f.get('name')}: content checksum differs or target checksum unavailable")
                        # Any current copy of it, whoever's (verification_coverage): one that its first owner handed to a
                        # colleague since is outdated, also where it was the administrator's own (lesson 295).
                        to = (f.get("shortcutDetails") or {}).get("targetId")
                        if to and (g.get("shortcutDetails") or {}).get("targetId") not in (
                                [c["target_id"] for c in self.db.copies_of(to) if not c["outdated"]] or [to]):
                            d.append(f"{f.get('name')}: shortcut target differs")
                        d += [f"{f.get('name')}: {x}" for x in setting_diffs(f, g)]
                d += [f"{g.get('name')}: on the target only" for k, g in tgt_items.items()
                      if k not in placed]
            if d:
                diffs.append({"item": label, "diffs": d})
        if items:
            notes.append(f"{items} item(s) inside them compared one by one")
        out = _section(len(drives), diffs, notes)
        out["coverageComplete"] = not drives
        out["notes"].append("Shared Drive member roles include users, groups, domains and public grants. Item scope covers mapped IDs, parents, names, types, settings, shortcuts and available binary checksums. Native features, comments and per-item access overrides are not yet certified by this tenant check.")
        if drives and out["status"] == "IDENTICAL":
            out["status"] = "INCOMPLETE"
        return out

    # -- rooms ----------------------------------------------------------------
    def _rooms(self, tenant: str) -> list[dict]:
        r = self.auth.directory(tenant).resources()
        return self._x(lambda: _pages(lambda t: r.calendars().list(
            customer="my_customer", pageToken=t), "items"))

    def rooms(self) -> dict:
        import calendar_resources
        src = self._rooms("source")
        tgt = {(r.get("resourceEmail") or "").lower(): r for r in self._rooms("target")}
        diffs = []
        for r in src:
            email = (r.get("resourceEmail") or "").lower()
            to = calendar_resources.resource_target(self.db, email)
            t = tgt.get((to or "").lower()) if to else None
            if t is None:
                diffs.append({"item": r.get("resourceName") or email, "diffs": ["not on the target"]})
                continue
            d = [f"{k} {r.get(k)!r} -> {t.get(k)!r}" for k in ROOM_KEYS if r.get(k) != t.get(k)]
            if d:
                diffs.append({"item": r.get("resourceName") or email, "diffs": d})
        return _section(len(src), diffs)

    # -- every user, from the per-user check ------------------------------------
    def per_user(self) -> dict:
        import db as db_module
        users = [r for r in self.db.all_identities() if r["entity_type"] == "user"]
        roll = db_module.verification_rollup(users, self.db.user_verifications())
        diffs = [{"item": u["user"], "diffs": [f"{v['service']}: differences"
                                               for v in u["services"] if v["verdict"] == "DIFFERENCES"]}
                 for u in roll["users"] if u["verdict"] == "DIFFERENCES"]
        out = _section(len(users), diffs)
        unchecked = [u["user"] for u in roll["users"] if u["verdict"] in ("NOT_VERIFIED", "INCOMPLETE")]
        if unchecked:
            out["notes"] = [f"{len(unchecked)} user(s) not checked one to one, or not completely: "
                            + ", ".join(unchecked[:10])]
            out["matched"] -= len(unchecked)
            if out["status"] == "IDENTICAL":
                out["status"] = "INCOMPLETE"
        out["totals"] = roll["totals"]
        return out

    def run(self, progress=print) -> dict:
        sections = {}
        for key, fn in (("users", self.users), ("groups", self.groups),
                        ("sharedDrives", self.shared_drives), ("rooms", self.rooms),
                        ("perUser", self.per_user)):
            if key == "rooms" and self._adminless():
                continue
            progress(f"tenant check: {key}...")
            try:
                sections[key] = fn()
            except Exception as exc:      # noqa: BLE001 - one section must not lose the rest
                log.exception("tenant check %s could not run", key)
                sections[key] = _section(0, [], error=f"{type(exc).__name__}: {str(exc)[:300]}")
            s = sections[key]
            progress(f"tenant check: {key}: {s['status']} ({s['matched']} of {s['compared']} "
                     f"identical{'; ' + s['error'] if s['error'] else ''})")
        verdict = max((s["status"] for s in sections.values()), key=RANK.get)
        return {"scopeVersion": 2, "source": self.settings.source_domain, "target": self.settings.target_domain,
                "checkedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "verdict": verdict, "sections": sections}


def report_path(account_id) -> str:
    import verify_sample
    return os.path.join(verify_sample.verify_dir(account_id), "tenant.json")


def latest(account_id) -> dict | None:
    try:
        with open(report_path(account_id), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def save(account_id, report: dict) -> str:
    path = report_path(account_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=1)
    os.replace(path + ".tmp", path)
    return path


def main(argv: list[str] | None = None) -> int:
    """Always exits 0 once the check ran: a non-zero exit reads as a crash to run_watch,
    and a tenant that is not 1:1 is a finding, not a crash."""
    from auth import AuthManager
    from config import Settings
    from db import MigrationDB
    from resilience import retry_on_google_error

    ap = argparse.ArgumentParser(description="One-to-one check of the whole tenant; writes nothing to either.")
    ap.add_argument("--account-id", type=int)
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = Settings(account_id=a.account_id)
    if why := user_signin.nobody(settings):
        print("NOT READY: " + why, flush=True)
        return 2
    db = MigrationDB(settings.db_path)
    report = TenantCheck(AuthManager(settings), db, settings,
                         retry=retry_on_google_error(max_retries=settings.max_retries)).run(
        progress=lambda m: print(m, flush=True))
    print(f"TENANT ONE-TO-ONE: {report['verdict']} -> {save(a.account_id, report)}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
