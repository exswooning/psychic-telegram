"""
shared_drives.py
================
Shared Drives (Team Drives), which the per-user engines cannot reach.

Why they need their own pass
----------------------------
Every other engine here migrates *a user's* data, driven by `identity_map`.
A shared drive belongs to no one: its files are owned by the drive itself, so
they appear in nobody's `'me' in owners` query and no user's migration ever
sees them. An org can therefore run a clean, fully reconciled per-user
migration and leave its largest single body of data untouched -- which is
exactly the failure this module exists to prevent.

What it does *not* re-implement
-------------------------------
The copying. `DriveMigrator` already knows how to walk a tree, run all three
transfer modes, translate ACLs, replay comments and restore modifiedTime,
and it has absorbed a long list of fixes along the way. Pointing it at a
shared drive root instead of a My Drive root reuses all of that; a parallel
engine would need every one of those fixes applied twice, and would drift.

Membership is the part that is genuinely different
--------------------------------------------------
A shared drive has drive-level roles (organizer, fileOrganizer, writer,
commenter, reader) that behave unlike per-file ACLs: they cascade to
everything inside, and losing an `organizer` leaves a drive nobody can
administer. They are migrated first, before any file, so that a run
interrupted half way leaves a drive its owners can still manage.

After the migration
-------------------
A catch-up follows what changed in the old drive since: its files as in
anybody's Drive, its name, its restrictions and its members. What somebody
did in the new Workspace stays: only what Bitport gave itself is changed or
taken away (lesson 248).

Who runs it
-----------
An admin, impersonating a user who can see the drive. `--all-drives` uses
domain-admin access to enumerate every shared drive in the tenant rather than
only those the impersonated user belongs to; without it the pass silently
covers just one person's memberships.

Enumerating is not reading
--------------------------
Domain-admin access covers `drives().list` and `permissions().list`, but
`files().list(corpora="drive")` has no such override -- it needs real
membership. Verified live, the admin gets:

    403 teamDriveMembershipRequired
    "The attempted action requires shared drive membership."

so --all-drives lists every drive in the tenant and then 403s on the first
one the admin is not in, losing the whole run's counts with it.

Granting the admin access is not the answer: SOURCE_SCOPES is
`drive.readonly` deliberately, so a source write is refused
(insufficientPermissions), and widening that scope would break both the
read-only guarantee and every deployment whose Admin Console grant does not
already include it. Instead each drive is read as one of its own members
(`reader_for`), a manager where there is one, or as a person in one of its
member groups (`readers`), which needs no write and no new scope. A drive nobody can read is reported and
skipped, not fatal.

    python3 shared_drives.py --inventory --all-drives
    python3 shared_drives.py --migrate --all-drives
"""

from __future__ import annotations

import failpoints
import progress
import argparse
import logging
import os
import sqlite3
import sys
import threading
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from account_in_use import careful, follows, keeps, signed_in_since      # noqa: E402
from auth import AuthManager            # noqa: E402
from config import NO_SERVICE, Settings      # noqa: E402
from pagination import as_called_now    # noqa: E402
from db import MigrationDB, not_there      # noqa: E402
from drive_engine import MADE_THERE, DriveMigrator, _grantee, _is_unreachable_grantee, put_share      # noqa: E402
from people_left import ended_there     # noqa: E402
from resilience import DailyQuotaGuard, PermanentAPIError      # noqa: E402
from verification_reads import no_service, off_there, status_of      # noqa: E402

log = logging.getLogger("shared_drives")

# Drive-level roles, most privileged first. Order matters on restore: a drive
# must regain an organizer before anything else, or it arrives unadministrable.
ROLE_ORDER = ["organizer", "fileOrganizer", "writer", "commenter", "reader"]


def _rank(p: dict) -> int:
    return ROLE_ORDER.index(p["role"]) if p.get("role") in ROLE_ORDER else len(ROLE_ORDER)


def closes(restriction) -> bool:
    """A drive's setting that takes something away from somebody. The download ban names whom."""
    return any(restriction.values()) if isinstance(restriction, dict) else bool(restriction)


class SharedDriveMigrator:
    def __init__(self, auth: AuthManager, db: MigrationDB, settings: Settings,
                 admin_user: str, target_admin: str, delta: bool = False):
        self.auth = auth
        self.db = db
        self.settings = settings
        self.admin_user = admin_user
        self.target_admin = target_admin
        self.delta = delta      # a catch-up
        self._signed_in: dict[str, str] = {}      # when each person last signed in to the new account, asked once a run
        self.stats = {"drives": 0, "members": 0, "files": 0, "folders": 0,
                      "skipped": 0, "failed": 0, "unmapped_members": 0,
                      "unreadable": 0, "external_members": 0,
                      "members_present": 0, "members_changed": 0, "members_removed": 0}
        # Mutated from every worker thread once drives migrate concurrently.
        # `stats[k] += 1` is read-modify-write, so without this two drives
        # finishing together silently lose a count -- and a number that
        # undercounts is worse than no number, because it looks like data.
        self._stats_lock = threading.Lock()

    # Resolved per access, never cached on the instance.
    #
    # These were built once in __init__, on whichever thread constructed the
    # migrator. Each holds an httplib2.Http, which is NOT thread-safe (it is
    # the first thing requirements.txt says about it), so once drives began
    # migrating concurrently every worker was hammering one shared object.
    # That is not a race that produces a wrong answer -- it aborts the
    # process at the C level:
    #
    #     rc=-6   corrupted size vs. prev_size
    #
    # AuthManager already caches services in threading.local() for exactly
    # this reason, so asking it each time is both correct and cheap.
    # DriveMigrator has always done it this way; this class had drifted.
    @property
    def src(self):
        return self.auth.source_drive(self.admin_user)

    @property
    def tgt(self):
        return self.auth.target_drive(self.target_admin)

    def _bump(self, key: str, n: int = 1) -> None:
        with self._stats_lock:
            self.stats[key] += n

    def _adminless(self) -> bool:
        return getattr(self.settings, "source_auth", "admin") == "user"

    def _can_act(self, email: str) -> bool:
        """Not as somebody whose old account has no Drive (lesson 316). Adminless: Bitport acts only as people who signed in
        (no delegation to anyone else)."""
        if self.db.conn.execute("SELECT 1 FROM audit_log WHERE status=? AND item_type='drive' AND lower(source_user)=? LIMIT 1",
                                (NO_SERVICE, email.lower())).fetchone():
            return False
        if not self._adminless():
            return True
        import oauth_store
        return email.lower() in {u.lower() for u in oauth_store.signed_in(self.settings.user_token_dir)}

    def _retry(self, fn, label: str):
        from resilience import retry_on_google_error
        return retry_on_google_error(max_retries=self.settings.max_retries, base_delay=self.settings.base_backoff,
                                     max_delay=self.settings.max_backoff, label=label)(fn)()

    def _key(self, drive_id: str) -> str:
        """The name the ledger keeps this drive under: whoever it was first migrated as. Looked for under the name of whoever
        runs it now, a drive that two signed-in people are in, or whose administrator is somebody else by now, was not found
        and arrived a second time, whole (lesson 250)."""
        row = self.db.conn.execute("SELECT source_user FROM id_mapping WHERE type='shared_drive' AND source_id=? "
                                   "ORDER BY created_at LIMIT 1", (drive_id,)).fetchone()
        return row[0] if row else self.admin_user

    # -- reading -------------------------------------------------------------
    def list_source_drives(self, all_drives: bool) -> list[dict]:
        """Without an administrator, those this person is asked about (`ours`)."""
        if not self._adminless():
            return self._listed(all_drives)
        own = {d for d, who in ours(self.auth, self.db, self.settings).items() if who == self.admin_user}
        return [d for d in self._listed() if d["id"] in own] if own else []

    def _listed(self, all_drives: bool = True, svc=None) -> list[dict]:
        out, token = [], None      # `svc`: the new side, which always has an administrator
        while True:
            kw = {"pageSize": 100, "pageToken": token,
                  "fields": "nextPageToken,drives(id,name,createdTime,restrictions)"}
            if all_drives and (svc is not None or not self._adminless()):
                kw["useDomainAdminAccess"] = True
            resp = self._retry(lambda kw=kw: (svc or self.src).drives().list(**kw).execute(), "drive.drives.list")
            out.extend(resp.get("drives", []))
            token = resp.get("nextPageToken")
            if not token:
                return out

    def count_drive(self, drive_id: str, reader: str | None = None) -> dict:
        """Files, folders and bytes in one shared drive, without copying.

        `reader` is whoever can actually see it (see reader_for). Defaults to
        the admin, which is correct only for drives the admin is in.
        """
        src = self.auth.source_drive(reader) if reader else self.src
        totals = {"files": 0, "folders": 0, "bytes": 0}
        token = None
        while True:
            resp = src.files().list(
                q="trashed = false", corpora="drive", driveId=drive_id,
                includeItemsFromAllDrives=True, supportsAllDrives=True,
                pageSize=1000, pageToken=token,
                fields="nextPageToken,files(id,mimeType,size)").execute()
            for f in resp.get("files", []):
                if f.get("mimeType") == "application/vnd.google-apps.folder":
                    totals["folders"] += 1
                else:
                    totals["files"] += 1
                    totals["bytes"] += int(f.get("size") or 0)
            token = resp.get("nextPageToken")
            if not token:
                return totals

    # -- access ---------------------------------------------------------------
    def _own(self, email: str) -> bool:
        """This tenant's own person: delegation can act as nobody else, an outside partner least of all."""
        domain = (getattr(self.settings, "source_domain", "") or "").lower()
        return bool(self.db.resolve_identity(email)) or bool(domain and email.lower().endswith("@" + domain))

    def _group_people(self, members: list[dict], roles: list[str] = ROLE_ORDER) -> list[str]:
        """This tenant's people in the drive's member groups, best role first: a group's people are members too.
        Read-only, with the group scope the group migration already holds; groups inside groups included."""
        if self._adminless():
            return []
        out: list[str] = []
        for g in sorted((p for p in members if p.get("type") == "group" and p.get("role") in roles
                         and p.get("emailAddress")), key=lambda p: roles.index(p["role"])):
            try:
                # ponytail: a group's first 200 people; one is enough to read, 200 copy 150 TB a day.
                resp = self._retry(lambda g=g: self.auth.source_directory().members().list(
                    groupKey=g["emailAddress"], includeDerivedMembership=True, maxResults=200).execute(),
                    "directory.members.list")
            except Exception as exc:      # noqa: BLE001 - another organisation's group, or no scope for groups
                log.warning("cannot list the people in %s: %s", g["emailAddress"], str(exc)[:120])
                continue
            out += [m["email"].lower() for m in resp.get("members", [])
                    if m.get("type", "USER") == "USER" and m.get("status", "ACTIVE") == "ACTIVE"
                    and m.get("email") and self._own(m["email"]) and self._can_act(m["email"])]
        return list(dict.fromkeys(out))

    def readers(self, members: list[dict]) -> list[str]:
        """Whom Bitport can read a drive with these members as, best first. Writes nothing.

        A manager, the admin before the others, for only a manager sees every folder and may copy every file; then this
        tenant's own members by role, then people in its groups. Somebody outside comes last: kept only because an unmapped
        person on a second domain of this tenant looks the same."""
        users = sorted((p for p in members if p.get("type") == "user" and p.get("emailAddress")
                        and self._can_act(p["emailAddress"])),
                       key=lambda p: (_rank(p), p["emailAddress"].lower() != self.admin_user.lower()))
        emails = [p["emailAddress"] for p in users]
        if self._adminless():
            # Listed without admin access, so whoever listed the drive is in it, through a group if not by name.
            return emails or ([self.admin_user] if self._can_act(self.admin_user) else [])
        own = [p for p in users if self._own(p["emailAddress"])]
        named = [p["emailAddress"] for p in own]
        if own and own[0]["role"] != ROLE_ORDER[0]:      # its managers may all be in a group
            named = self._group_people(members, ROLE_ORDER[:1]) + named
        return named or self._group_people(members) + emails

    def reader_for(self, drive_id: str, name: str = "") -> str | None:
        """Someone who can actually read this drive, or None if nobody can.

        Domain-admin access is not a skeleton key. It covers `drives().list`
        and `permissions().list`, which is why --all-drives can enumerate the
        whole tenant -- but `files().list(corpora="drive")` has no such
        override. Google is explicit about it (verified live):

            403 teamDriveMembershipRequired
            "The attempted action requires shared drive membership."

        So --all-drives lists drives the admin does not belong to and then
        403s on the first one, taking the whole run with it.

        The fix is NOT to grant the admin access. SOURCE_SCOPES is
        `drive.readonly` on purpose -- "a source credential that cannot write
        is a structural guarantee, not just a policy" (config.py) -- so
        permissions().create against the source is refused with
        insufficientPermissions, and widening the scope to get around that
        would break the guarantee AND every deployment whose Admin Console
        grant does not already include it.

        A shared drive always has members, and domain-wide delegation can
        impersonate any of them. So read as a member instead: no source
        write, no new scope, nothing to undo afterwards. Organizer first
        merely because it is the role least likely to lose access mid-run.
        """
        try:
            members = self._members(drive_id)
        except Exception as exc:      # noqa: BLE001 - one drive must not lose the rest
            log.warning("cannot list members of %r: %s", name or drive_id,
                        str(exc)[:120])
            # On the record: one refused listing skipped a whole drive with a log line only (lesson 165).
            if self._adminless() and status_of(exc) == 403:      # who only views or comments in a drive is not told
                self.db.log_audit(self._key(drive_id), drive_id, "shared_drive", "SKIPPED_NO_READABLE_MEMBER",
                                  f"{name}: nobody who signed in may see who is in it, so it was not migrated. Have one of its "
                                  "managers sign in: the next catch-up migrates it")
                return None
            self.db.log_audit(self._key(drive_id), drive_id, "shared_drive", "FAILED",
                              f"{name}: its members could not be listed, so nothing was copied: {str(exc)[:200]}")
            return None
        people = self.readers(members)
        if not people:
            self.db.log_audit(self._key(drive_id), drive_id, "shared_drive",
                              "SKIPPED_NO_READABLE_MEMBER",
                              f"{name}: nobody to read it as, by name or in its groups")
            log.warning("no member can read %r -- skipping", name or drive_id)
            return None
        return people[0]

    def copiers_for(self, drive_id: str, managers_only: bool = False) -> list[str]:
        """Who can copy this drive's files out: its managers first, then content
        managers and contributors -- every role that can copy any file in it -- who
        are this tenant's own users, so delegation can act as them.

        Google allows each account 750 GB of uploads and copies a day, charged to
        whoever makes the copy, so one account moves a 5 TB drive in a week; the
        engine copies as each of these in turn, and only those it needs are used.
        A move run takes Managers only: only a Manager may move a shared drive's files
        to another organisation."""
        try:
            members = self._members(drive_id)
        except Exception:      # noqa: BLE001 - the reader alone still copies
            return []
        can_copy = ROLE_ORDER[:1 if managers_only else 3]   # organizer[, fileOrganizer, writer]
        found = [p for p in members if p.get("type") == "user"
                 and p.get("role") in can_copy and p.get("emailAddress")
                 and self.db.resolve_identity(p["emailAddress"]) and self._can_act(p["emailAddress"])]
        found.sort(key=lambda p: can_copy.index(p["role"]))
        if found:
            return [p["emailAddress"] for p in found]
        # Nobody by name: the people in its groups hold the group's role.
        return [e for e in self._group_people(members, can_copy) if self.db.resolve_identity(e)]

    def _members(self, drive_id: str, svc=None) -> list[dict]:
        out, token = [], None
        while True:      # `svc`: the new side, which always has an administrator
            resp = self._retry(lambda t=token: (svc or self.src).permissions().list(
                fileId=drive_id, supportsAllDrives=True,
                useDomainAdminAccess=svc is not None or not self._adminless(), pageSize=100, pageToken=t,
                fields=("nextPageToken,permissions(id,type,role,"
                        "emailAddress,domain)")).execute(), "drive.members.list")
            out.extend(as_called_now(resp.get("permissions", [])))
            token = resp.get("nextPageToken")
            if not token:
                return out

    # -- writing -------------------------------------------------------------
    def migrate_all(self, all_drives: bool, workers: int | None = None) -> dict:
        """Every shared drive, several at a time.

        This ran one drive after another. A tenant's shared drives are
        independent trees with no ordering between them, so the only thing
        that serialised them was the loop -- and the per-drive work is
        almost entirely waiting on Google, which is exactly what overlaps
        well. Measured on three seeded drives (48 files): 88.7s serial.

        Concurrency is bounded and quota-safe by construction: every
        DriveMigrator shares the process-wide adaptive project limiter (see
        drive_engine._project_limiter), so N drives in flight present the
        same total rate to Google as one -- they just stop taking turns to
        wait for it. Ledger writes are already serialised behind
        MigrationDB's own lock.

        Deliberately modest, and NOT sized from the box's core count: the
        work is IO-bound on someone else's API, and in download_upload mode
        each drive in flight also holds file buffers. Two is a real win over
        one without turning a small VPS into the swap stall resources.py
        exists to prevent.
        """
        drives = self.list_source_drives(all_drives)
        n = max(1, int(workers if workers is not None
                       else getattr(self.settings, "shared_drive_workers", 2)))
        # [done/total] per drive, for the Jobs page's Progress and ETA.
        done, lock = [0], threading.Lock()
        print(f"  [0/{len(drives)}] shared drives", flush=True)

        def counted(drive: dict) -> None:
            self._safe_migrate_one(drive)
            with lock:
                done[0] += 1
                print(f"  [{done[0]}/{len(drives)}] {drive.get('name') or drive.get('id')}", flush=True)

        if n == 1 or len(drives) < 2:
            for drive in drives:
                counted(drive)
            return dict(self.stats)

        from concurrent.futures import ThreadPoolExecutor
        log.info("migrating %d shared drive(s), %d at a time", len(drives), n)
        with ThreadPoolExecutor(max_workers=n) as pool:
            # list() so an exception surfaces here rather than being
            # swallowed by the iterator never being drained.
            list(pool.map(counted, drives))
        return dict(self.stats)

    def _safe_migrate_one(self, drive: dict) -> None:
        """One drive must not take the rest of the run down with it.

        Serially this was already true -- _migrate_one catches its own
        failures -- but an exception escaping inside a pool cancels nothing
        and reports nowhere useful, so it is caught here as well.
        """
        try:
            self._migrate_one(drive)
        except Exception as exc:      # noqa: BLE001
            name = drive.get("name") or drive.get("id")
            log.exception("[%s] shared drive failed outright", name)
            self.db.log_audit(self._key(drive.get("id") or "?"), drive.get("id") or "?",
                              "shared_drive", "FAILED",
                              f"{type(exc).__name__}: {exc}")
            self._bump("failed", 1)

    def _migrate_one(self, drive: dict) -> None:
        src_id, name = drive["id"], drive.get("name") or "Shared drive"

        # Who can read this one. Not the admin by default: the admin is not a
        # member of every drive in the tenant, and files().list refuses with
        # teamDriveMembershipRequired for the ones it isn't.
        reader = self.reader_for(src_id, name)
        if reader is None:
            self._bump("unreadable", 1)
            return

        key, settings, new = self._key(src_id), self.settings, False
        tgt_id, there = self.db.get_target_id(key, src_id, "shared_drive"), {"name": name}
        if tgt_id:
            self._bump("skipped", 1)
            there = self._there(tgt_id)
            if there is None:
                if not self.delta:
                    raise RuntimeError(f"{name} was deleted in the new Workspace, so nothing can be migrated into it")
                log.info("[%s] was deleted in the new Workspace and stays so", name)
                return
            if self.delta and self._worked_in(key, src_id, tgt_id):
                settings = careful(settings)      # what somebody did there stays (lesson 210)
        elif self.settings.dry_run:
            log.info("[DRY RUN] would create shared drive %r", name)
            self._bump("drives", 1)
            return
        else:
            try:
                tgt_id, new = self._create_target_drive(src_id, name), True
            except Exception as exc:  # noqa: BLE001
                self.db.log_audit(key, src_id, "shared_drive", "FAILED", str(exc))
                self._bump("failed", 1)
                return
            self.db.record_mapping(key, src_id, tgt_id, "shared_drive", source_name=name)
            self._bump("drives", 1)
            there.update(self._there(tgt_id) or {})      # a new Workspace may close its drives by itself

        # An earlier pass's "nobody could read it" or refused listing is settled: the gate reads it (lesson 167). So is
        # another person's try at it.
        if (self.db.get_audit(key, src_id, "shared_drive") or {"status": "SUCCESS"})["status"] != "SUCCESS":
            self.db.log_audit(key, src_id, "shared_drive", "SUCCESS", f"{name}: read and being copied")
        if not self.settings.dry_run:
            with self.db.write() as conn:
                conn.execute("DELETE FROM audit_log WHERE item_type='shared_drive' AND item_id=? AND source_user<>? "
                             "AND status<>'SUCCESS'", (src_id, key))

        self._follow_drive(key, drive, tgt_id, there, settings, new)
        # Members before files: an interrupted run must not leave a drive that
        # nobody on the target can administer.
        self._sync_members(src_id, tgt_id, name, settings)
        self._copy_contents(src_id, tgt_id, name, reader, settings)

    def _there(self, tgt_id: str) -> dict | None:
        """The new drive as it is now; None once somebody there deleted it."""
        try:
            return self._retry(lambda: self.tgt.drives().get(
                driveId=tgt_id, useDomainAdminAccess=True, fields="name,restrictions").execute(), "drive.drives.get")
        except PermanentAPIError as exc:
            if "HTTP 404" in str(exc):
                return None
            raise

    def _worked_in(self, key: str, src_id: str, tgt_id: str) -> bool:
        """Somebody may be at work in the new drive: one of its people has signed in to their new account since it was made
        there, or it is open to somebody whose sign-in cannot be asked for (an outsider, a group nobody can list). Bitport's
        own account counts only where it is a member of the old drive too."""
        try:
            old, new = self._members(src_id), self._members(tgt_id, self.tgt)
        except Exception as exc:      # noqa: BLE001 - unknown is in use: a named difference is better than work undone
            log.warning("cannot read who is in %s; treated as in use: %s", src_id, str(exc)[:200])
            return True
        mapped = lambda email: (self.db.resolve_identity(email) or "").lower()
        people = {_grantee(p)[1] for p in new if p.get("type") == "user"}
        if self.target_admin.lower() not in {mapped(p.get("emailAddress")) for p in old}:
            people.discard(self.target_admin.lower())
        for group in (p for p in old if p.get("type") != "user"):
            inside = self._group_people([group])
            if not inside:
                return True
            people |= {mapped(e) for e in inside}
        since = self.db.conn.execute("SELECT created_at FROM id_mapping WHERE source_user=? AND source_id=? "
                                     "AND type='shared_drive'", (key, src_id)).fetchone()[0]
        return any(signed_in_since(self.auth, who, since, self._signed_in) for who in sorted(people - {""}))

    def _follow_drive(self, key: str, drive: dict, tgt_id: str, there: dict, settings, new: bool) -> None:
        """The drive's name, and who may open, download and share what is in it, as the old drive has them. A new drive is as
        open as Google makes it: one closed to everybody but its members arrived open until lesson 251. So this comes before
        anybody is let in and any file lands, and a refusal ends the drive's turn."""
        flat = lambda d: {"name": d.get("name"), **(d.get("restrictions") or {})}      # noqa: E731
        mark = lambda what: f"shared_drive:{tgt_id}:{what}"      # noqa: E731
        now = flat(there)
        due = {what: old for what, old in flat(drive).items()
               if old is not None and follows(self.db, settings, key, mark(what), old, now.get(what))}
        # The first time only what closes the drive: where the new Workspace closes its drives by itself, that is not
        # Bitport's to open.
        send = {what: old for what, old in due.items() if closes(old) or self.db.mirror_fingerprint(key, f"setting:{mark(what)}")}
        if "downloadRestriction" in send:      # Google takes the download ban in one of its two forms, not in both
            send.pop("copyRequiresWriterPermission", None)
        if send:
            body = {"name": send.pop("name")} if "name" in send else {}
            now = flat(self._change_drive(tgt_id, {**body, **({"restrictions": send} if send else {})}, new))
        for what, old in due.items():
            if now.get(what) is not None:      # not read yet: the next run notes it
                self.db.setting_carried(key, mark(what), old, now[what])

    def _change_drive(self, tgt_id: str, body: dict, new: bool) -> dict:
        """The drive as Google answers it is now."""
        for left in range(9 if new else 0, -1, -1):
            try:
                return self._retry(lambda: self.tgt.drives().update(
                    driveId=tgt_id, useDomainAdminAccess=True, body=body, fields="name,restrictions").execute(), "drive.drives.update")
            except PermanentAPIError as exc:
                # Google makes a drive and says for half a minute that it does not exist (GAM's notes on Shared Drives).
                if not left or "HTTP 404" not in str(exc):
                    raise
                time.sleep(10)

    def _create_target_drive(self, src_id: str, name: str) -> str:
        """Create the target drive, safely under a retry and a resend.

        It was a bare create with a random requestId: a transport resend of a
        create whose response was lost got 409 "requestId has already been
        used", recorded FAILED, and returned before members or contents --
        SEEDED-SD-10 lost that way. Now: through the retry wrapper, with a
        requestId derived from the source drive (a resend is the SAME request),
        and on a 409 the drive that request made is adopted -- an unmapped
        target drive of the same name. None (the id was spent on a drive since
        deleted, e.g. by a reset) -> one retry with a fresh id.
        """
        from resilience import PermanentAPIError, retry_on_google_error

        def create(request_id: str) -> str:
            return retry_on_google_error(
                max_retries=self.settings.max_retries,
                base_delay=self.settings.base_backoff,
                max_delay=self.settings.max_backoff, label="drive.drives.create",
            )(lambda: failpoints.hit("shareddrive.created", self.tgt.drives().create(
                requestId=request_id, body={"name": name}).execute()))()["id"]

        derived = uuid.uuid5(uuid.NAMESPACE_URL, "bitport-shared-drive:"
                             f"{self.settings.target_domain}:{src_id}").hex
        try:
            return create(derived)
        except PermanentAPIError as exc:
            if "HTTP 409" not in str(exc):
                raise
        adopted = self._unmapped_target_drive(name)
        if adopted:
            log.info("[%s] adopting target shared drive %s created by an earlier "
                     "attempt", name, adopted)
            return adopted
        return create(uuid.uuid4().hex)

    def _unmapped_target_drive(self, name: str) -> str | None:
        """The newest target drive with this name that no source drive owns."""
        esc = name.replace("\\", "\\\\").replace("'", "\\'")
        drives = self.tgt.drives().list(
            q=f"name = '{esc}'", useDomainAdminAccess=True, pageSize=100,
            fields="drives(id,name,createdTime)").execute().get("drives", [])
        free = [d for d in drives if not self.db.conn.execute(
            "SELECT 1 FROM id_mapping WHERE type='shared_drive' AND target_id=?",
            (d["id"],)).fetchone()]
        free.sort(key=lambda d: d.get("createdTime") or "", reverse=True)
        return free[0]["id"] if free else None

    def _sync_members(self, src_id: str, tgt_id: str, name: str, settings=None) -> None:
        """The drive's members, its managers first: an interrupted run must not leave a drive nobody can administer.

        A catch-up follows what changed in the old drive since: somebody let in, given another role, taken out. It changes
        and takes away only what Bitport gave itself, by its own record, as it does for a file's shares: whoever was let in,
        given another role or taken out in the new Workspace stays so. Until lesson 248 it only ever added: who had left the
        old drive kept the new one, and who was taken out there was back within half an hour. A full run still puts every old
        member's role back, and takes nothing away."""
        key, keep, mine = self._key(src_id), keeps(settings or self.settings), (self.target_admin or "").lower()

        def unread(which: str, exc: Exception) -> None:
            self.db.log_audit(key, src_id, "shared_drive_member", "FAILED", f"could not list {which}members of {name}: {exc}")
            self._bump("failed", 1)
        try:
            members = self._members(src_id)
        except Exception as exc:  # noqa: BLE001
            return unread("", exc)
        # Who already holds which role on the target, read once. Re-granting
        # every member of an already-mapped drive was ~99% of every
        # whole-tenant run's shared-drive step: measured live, ~300 creates and
        # 2.5-3.5 min per drive against 2.5 s for its content walk -- 36 min
        # for 20 drives that were already fully migrated. A list is ~3 calls.
        try:
            there = {_grantee(p)[1]: p for p in self._members(tgt_id, self.tgt)}
        except Exception as exc:      # noqa: BLE001
            if self.delta:      # nothing to compare with, so nothing is changed
                return unread("the new Workspace's ", exc)
            there = {}      # unknown means grant as before
        # Listed this time: an earlier run's "could not list members" sat under the drive's id, a key no member
        # row ever writes, and read as a failure for good (lesson 121). Same key, so this row replaces it.
        earlier = self.db.get_audit(key, src_id, "shared_drive_member")
        if earlier is not None and earlier["status"] == "FAILED" and not self.settings.dry_run:
            self.db.log_audit(key, src_id, "shared_drive_member", "SUCCESS", f"members of {name} listed")
        if self.delta and mine not in there:
            raise RuntimeError(f"{self.target_admin} was taken out of {name} in the new Workspace, and Bitport migrates into it "
                               "as that account: make it a manager there again and the next run goes on")

        given, wanted = self._given(key, src_id, name, members, there), {}
        for p in sorted(members, key=_rank):
            body = self._grant_for(p, key, src_id, name)
            if body:      # two people who became one keep the better role
                wanted.setdefault(_grantee(body)[1], body)

        def write(who: str, status: str, what: str, call) -> bool:
            """`call` on the new drive, and its record; a refusal is one under a key of its own, for the record of what
            Bitport gave is what a later change goes by."""
            if self.settings.dry_run:
                return True
            try:
                call()
            except Exception as exc:  # noqa: BLE001
                if "already" not in str(exc).lower():
                    gone = _is_unreachable_grantee(exc)
                    self.db.log_audit(key, f"{src_id}:{who}" + (":change" if who in there else ""), "shared_drive_member",
                                      "SKIPPED_GRANTEE_NOT_ON_GOOGLE" if gone else "FAILED", f"{what} on {name}: {exc}")
                    self._bump("skipped" if gone else "failed", 1)
                return False
            # Audited, not just counted: nothing could answer "who got organizer on this drive, and when" after the run.
            self.db.log_audit(key, f"{src_id}:{who}", "shared_drive_member", status, f"{what} on {name}")
            return True

        def only_manager(who: str) -> bool:
            return there[who].get("role") == "organizer" and not any(
                p.get("role") == "organizer" for w, p in there.items() if w != who)

        for who, body in wanted.items():
            now, role = there.get(who), body["role"]
            was = now and now.get("role")
            if now and (was == role or who == mine or only_manager(who)      # Bitport's own account stays its manager
                        or self.delta and given.get(who) != was and (keep or who in given)):
                self._bump("members_present", 1)
                if self.delta and keep and who not in given and who != mine:
                    write(who, "SUCCESS", f"{MADE_THERE}: {role}", lambda: None)
            elif not now and keep and who in given:
                continue      # taken out by somebody there
            elif write(who, "SUCCESS", role, lambda: put_share(
                    self.tgt, lambda fn: self._retry(fn, "drive.members.write"), tgt_id, body, now)):
                self._bump("members_changed" if now else "members", 1)
                there[who] = {**(now or {}), **body}
        # The old drive has them no more, and who stays in this one is in it by somebody here: let in again there, they are new.
        gone = [f"{src_id}:{who}" for who in given if self.delta and who not in wanted and (there.get(who) or {}).get("role") != given[who]]
        for who, p in list(there.items()) if self.delta else ():
            role = p.get("role")
            if (who not in wanted and who != mine and given.get(who) == role and not only_manager(who)
                    and ended_there(self.auth, self.db, self.settings, who)
                    and write(who, "REMOVED_ON_SOURCE", role, lambda: self._retry(lambda: self.tgt.permissions().delete(
                        fileId=tgt_id, permissionId=p["id"], supportsAllDrives=True).execute(), "drive.members.delete"))):
                self._bump("members_removed", 1)
                del there[who]
        if not self.settings.dry_run:
            self.db.forget_grants(key, gone, "shared_drive_member")

    def _given(self, key: str, src_id: str, name: str, members: list[dict], there: dict) -> dict[str, str]:
        """{address: the role Bitport gave it in this drive, "" where somebody there let them in}, by its own records.

        Until lesson 248 a person had one record for all their drives, the last one's: where it names this drive and the role
        they still have there, it becomes this drive's own. And each run says afresh who could not be given a role, so what
        the last one said goes."""
        mine = (key, f"{src_id}:", f"{src_id};")
        if not self.settings.dry_run:
            with self.db.write() as conn:
                conn.executemany(
                    "UPDATE OR REPLACE audit_log SET item_id=? WHERE source_user=? AND item_id IN (?,?) AND "
                    "item_type='shared_drive_member' AND status='SUCCESS' AND error_message=?",
                    [(f"{src_id}:{who}", key, who, p.get("emailAddress"), f"{p.get('role')} on {name}") for who, p in there.items()])
                conn.execute("DELETE FROM audit_log WHERE source_user=? AND item_id>=? AND item_id<? AND "
                             "item_type='shared_drive_member' AND status NOT IN ('SUCCESS','REMOVED_ON_SOURCE')", mine)
                conn.executemany(
                    "DELETE FROM audit_log WHERE source_user=? AND item_id=? AND item_type='shared_drive_member' AND "
                    "(status<>'SUCCESS' OR error_message LIKE '%once their account existed')",
                    [(key, p["emailAddress"]) for p in members if p.get("emailAddress")])
        given = {}
        for r in self.db.conn.execute("SELECT item_id, error_message FROM audit_log WHERE source_user=? AND item_id>=? AND item_id<? "
                                      "AND item_type='shared_drive_member' AND status='SUCCESS'", mine):
            role = (r["error_message"] or "").split(" ")[0]
            if role in ROLE_ORDER or (r["error_message"] or "").startswith(MADE_THERE):
                given[r["item_id"][len(src_id) + 1:]] = role if role in ROLE_ORDER else ""
        return given

    def _grant_for(self, p: dict, key: str, src_id: str, name: str) -> dict | None:
        """The new drive's grant for a member of the old one; None, and on record why, where there is nobody to give it to.

        A person or a group of this migration goes by their new address, the old domain becomes the new one, and somebody
        outside stays as they are: they are not in identity_map and never will be, and their address is as valid there.
        Dropped, an outside partner kept their grants on single files and lost the membership, the access that cascades."""
        kind, role, who = p.get("type"), p.get("role", "reader"), (p.get("emailAddress") or "").lower()
        old = (self.settings.source_domain or "").lower()
        if kind == "domain" and p.get("domain"):
            domain = p["domain"].lower()
            return {"type": "domain", "role": role, "domain": self.settings.target_domain if domain == old else domain}
        if kind in ("user", "group") and who:
            new = (self.db.resolve_identity(who) or (self.db.target_for_source_id(who, ("group",)) if kind == "group" else None)
                   or (who if who.split("@")[-1] != old else None))
            if new:
                self._bump("external_members", int(kind == "user" and new == who))
                return {"type": kind, "role": role, "emailAddress": new}
        if kind == "user" and who:      # in the old domain with no new account: nobody to grant it to
            status, why, stat = "SKIPPED_UNMAPPED_IDENTITY", "no target account", "unmapped_members"
        elif kind == "group" and who:
            status, why, stat = "SKIPPED_NOT_A_USER", f"group {who} is not on the target yet (groups are migrated first)", "skipped"
        else:      # a deleted account's leftover. Granted to "", it sat as a run's last FAILED row under an empty key
            status, why, stat = "SKIPPED_UNMAPPED_IDENTITY", "member has no emailAddress (likely a deleted account)", "skipped"
        self.db.log_audit(key, f"{src_id}:{who or p.get('id') or '(no-email)'}", "shared_drive_member", status,
                          f"{why}; role={role} lost on {name}")
        self._bump(stat, 1)
        return None

    def _copy_contents(self, src_id: str, tgt_id: str, name: str,
                       reader: str | None = None, settings=None) -> None:
        """Hand the tree to the engine that already knows how to copy one, and how a catch-up follows one."""
        key, settings = self._key(src_id), settings or self.settings
        quota = DailyQuotaGuard(self.db, self.target_admin,
                                settings.effective_upload_cap())
        engine = DriveMigrator(self.auth, self.db, settings,
                               key, self.target_admin, quota)
        engine.shared_drive = src_id
        engine.target_drive_id = tgt_id
        # Read as the member, but keep the drive's own key as source_user so the
        # ledger keys stay stable: which member happens to be readable can change
        # between runs, and a moving key would re-copy the whole drive
        # instead of resuming it. A name, not a client: a client built here
        # belongs to this thread, and the engine's file pool would share it.
        engine.reader = reader or self.admin_user
        engine.copiers = self.copiers_for(
            src_id, managers_only=self.settings.transfer_mode == "move") or [engine.reader]
        try:
            with progress.at_work(key):
                result = engine.run(delta=self.delta)
        except Exception as exc:  # noqa: BLE001 - one drive must not lose the rest
            # log.exception, not str(exc). The first real run of this module
            # failed with "Error binding parameter 1 - probably unsupported
            # type" -- a sqlite3 InterfaceError raised somewhere inside a
            # full tree walk -- and the one-line message recorded here was
            # the only trace of it. A bare str() on an exception from
            # arbitrarily deep code names the symptom and hides the site,
            # which turns a five-minute fix into a bisect.
            log.exception("[%s] shared drive %r contents failed", name, src_id)
            self.db.log_audit(key, src_id, "shared_drive",
                              "FAILED", f"contents: {type(exc).__name__}: {exc}")
            self._bump("failed", 1)
            return
        self._bump("files", result.get("files", 0))
        self._bump("folders", result.get("folders", 0))
        self._bump("failed", result.get("failed", 0))
        self.db.log_audit(key, src_id, "shared_drive", "SUCCESS",
                          f"{result.get('files', 0)} file(s) {'new or changed ' if self.delta else ''}in {name}")


def migrators(auth: AuthManager, db: MigrationDB, settings: Settings, delta: bool = False) -> list[SharedDriveMigrator]:
    """As whom the old Workspace's shared drives are listed, each drive by one of them: its administrator is told of every one;
    without one, everybody who signed in is told of those they are in."""
    people = [settings.source_admin]
    if getattr(settings, "source_auth", "admin") == "user":
        import oauth_store
        people = oauth_store.signed_in(settings.user_token_dir)
    return [SharedDriveMigrator(auth, db, settings, who, settings.target_admin, delta) for who in people]


_ASKING = threading.Lock()


def ours(auth: AuthManager, db: MigrationDB, settings: Settings) -> dict[str, str]:
    """{shared drive of the old Workspace itself: whom to ask about it, "" where nobody can say now}, looked up once a run.

    People can be in another organisation's drives too, or hold single files of one. Those stay where they are, and what
    somebody may open there is seen to like any outsider's share (drive_engine._external_access). The last scan's list was
    asked instead: a drive made since counted as an outsider's, and without an administrator, where there was no such list,
    every drive did, while this pass migrated a partner company's whole drive as the client's own (lesson 272).

    What Google does not answer, however often it is asked, decides nothing until the next run asks again. Taken for "not for
    them to see", it made a partner's drive ours because one of our people had worked in it last (lesson 306)."""
    with _ASKING:      # everybody's own pass comes here at once
        own = db.__dict__.get("_our_drives")
        if own is None:
            own = db.__dict__["_our_drives"] = _whose(auth, db, settings)
    return own


def undecided(db: MigrationDB, drives: set[str]) -> set[str]:
    """Those of these shared drives that `ours` may have missed: in this run somebody could not be asked which they are in."""
    return drives if db.__dict__.get("_drives_unread") else set()


def _whose(auth: AuthManager, db: MigrationDB, settings: Settings) -> dict[str, str]:
    seen: dict[str, list[SharedDriveMigrator]] = {}
    names, answered, unread, off = {}, [], False, not_there(db.conn)
    for mig in migrators(auth, db, settings):
        try:
            if mig._adminless() and (mig.admin_user, "drive") in off and off_there(auth, mig.admin_user, "drive"):
                answered.append((mig.admin_user,))      # as below, known since the last run: one question, not a minute of tries
                continue
            for d in mig._listed():
                seen.setdefault(d["id"], []).append(mig)
                names[d["id"]] = d.get("name") or d["id"]
            answered.append((mig.admin_user,))
        except Exception as exc:      # noqa: BLE001 - a sign-in that ended, an administrator without a Drive of their own
            if no_service(exc) and (mig._adminless() or not _somebody_in_one(auth, db, settings, off)):
                answered.append((mig.admin_user,))      # no Drive in the old Workspace: in none that they could open (lesson 316)
                continue
            log.warning("the shared drives %s is told of could not be listed: %s", mig.admin_user, str(exc)[:200])
            if isinstance(exc, RuntimeError):      # resilience's word for "no answer"
                unread = True
                db.log_audit(mig.admin_user, "drives", "shared_drive", "FAILED",
                             (f"which shared drives {mig.admin_user} is in could not be read" if mig._adminless() or not no_service(exc) else
                              f"the old Workspace's shared drives could not be listed: {mig.admin_user}, its administrator, has no Drive "
                              "there. Give them a licence") + f": {str(exc)[:200]}")
            if not mig._adminless():
                seen = {d: [mig] for d in _scanned(db)}
    # Bitport's own drives in the new Workspace, which copies pass through, have the old accounts as managers too.
    new = {d for d, name in names.items() if name.startswith(settings.staging_drive_prefix)}
    if seen and getattr(settings, "source_auth", "admin") == "user":
        mig = _for_repair(auth, db, settings, "")
        try:
            new |= {d["id"] for d in mig._listed(svc=mig.tgt)}
        except Exception as exc:      # noqa: BLE001 - an edition without shared drives
            log.warning("the new Workspace's own shared drives could not be listed: %s", str(exc)[:200])
    whose: dict[str, str | None] = {}
    for d, people in seen.items():
        if d in new and people[0]._adminless():
            continue
        try:
            whose[d] = _asked_about(d, people)
        except RuntimeError as exc:
            whose[d] = ""
            db.log_audit(people[0]._key(d), d, "shared_drive", "FAILED",
                         f"{names[d]}: whose it is could not be read, so nothing was copied: {str(exc)[:200]}")
    for (d,) in db.conn.execute("SELECT DISTINCT source_id FROM id_mapping WHERE type='shared_drive'").fetchall():
        whose.setdefault(d, "")      # migrated, and the sign-ins of those in it have ended: still no outsider's
    with db.write() as conn:      # what an earlier run could not read is settled, and nothing of a partner's is owed
        conn.executemany("DELETE FROM audit_log WHERE item_type='shared_drive' AND item_id='drives' AND source_user=?", answered)
        if not unread:
            conn.executemany("DELETE FROM audit_log WHERE item_type='shared_drive' AND item_id=? AND status<>'SUCCESS'",
                             [(d,) for d, who in whose.items() if who is None])
    db.__dict__["_drives_unread"] = unread
    return {d: who for d, who in whose.items() if who is not None}


def _somebody_in_one(auth: AuthManager, db: MigrationDB, settings: Settings, off: dict) -> bool:
    """Is anybody of this migration in a shared drive? Asked once of each while the old administrator, who is told of every one,
    has no Drive (no licence, or its subscription has ended): where nobody is, there is none to miss (lesson 325)."""
    for r in db.all_identities():
        if r["entity_type"] != "user" or (r["source_email"], "drive") in off:
            continue
        try:
            there = auth.source_drive(r["source_email"]).drives().list(pageSize=100, fields="drives(name)").execute()
        except Exception as exc:      # noqa: BLE001 - whoever has no Drive is in none; who did not answer may be
            if no_service(exc):
                continue
            return True
        if any(not (d.get("name") or "").startswith(settings.staging_drive_prefix) for d in there.get("drives", [])):
            return True
    return False


def _scanned(db: MigrationDB) -> list[str]:
    """The old Workspace's shared drives as of the last scan."""
    try:
        return [r[0] for r in db.conn.execute("SELECT drive_id FROM discovery_shared_drives")]
    except sqlite3.OperationalError:      # none yet
        return []


def _asked_about(drive_id: str, people: list[SharedDriveMigrator]) -> str | None:
    """Which of these, who were all told of a shared drive, to ask about it; None where it is another organisation's.

    An administrator is told of their own Workspace's alone. To anybody else no field says whose a drive is, but its managers
    do: another organisation's are its own people. Who only views or comments may not see them
    (https://developers.google.com/workspace/drive/api/guides/ref-roles); then those who last changed something in it say so.
    Where nothing does, it is taken for ours and named, for it cannot be migrated. One migrated already stays ours.
    Raises while Google does not answer."""
    first = people[0]
    if not first._adminless():
        return first.admin_user
    migrated, unsaid, able = bool(first.db.target_for_source_id(drive_id, ("shared_drive",))), None, list(people)
    for mig in people:
        try:
            managers = [p.get("emailAddress") or "" for p in mig._members(drive_id) if p.get("role") == ROLE_ORDER[0]]
        except Exception as exc:      # noqa: BLE001 - not for this one to see
            log.debug("%s may not see who is in %s", mig.admin_user, drive_id, exc_info=True)
            if no_service(exc) and len(able) > 1:      # their Drive went away meanwhile: the others are asked
                able.remove(mig)
            else:
                unsaid = exc if isinstance(exc, RuntimeError) else unsaid
            continue
        return mig.admin_user if migrated or any(map(mig._own, managers)) or not any(managers) else None
    first = able[0]
    if migrated:
        return first.admin_user
    if unsaid:
        raise unsaid
    try:
        files = first._retry(lambda: first.src.files().list(
            corpora="drive", driveId=drive_id, includeItemsFromAllDrives=True, supportsAllDrives=True, pageSize=100,
            orderBy="modifiedTime desc", fields="files(lastModifyingUser(emailAddress))").execute(), "drive.files.list")["files"]
    except RuntimeError:
        raise
    except Exception:      # noqa: BLE001
        log.warning("cannot tell whose shared drive %s is", drive_id, exc_info=True)
        files = []
    by = [(f.get("lastModifyingUser") or {}).get("emailAddress") or "" for f in files]
    return first.admin_user if any(map(first._own, by)) or not by else None


def _for_repair(auth: AuthManager, db: MigrationDB, settings: Settings, person: str) -> SharedDriveMigrator:
    """Without an administrator, as `person`, whose sign-in brought the drive."""
    adminless = getattr(settings, "source_auth", "admin") == "user"
    return SharedDriveMigrator(auth, db, settings, person if adminless else settings.source_admin, settings.target_admin, True)


def repairable(auth: AuthManager, db: MigrationDB, settings: Settings, person: str, tgt_id: str | None, asked: bool) -> bool:
    """Whether a repair may put right what is in this new shared drive: Bitport migrated it, it is still there with Bitport's
    account in it (to whom is not in a drive, everything in it reads as deleted), and a person ordered the repair or nobody is
    at work in the drive yet (lesson 267)."""
    row = db.conn.execute("SELECT source_user, source_id FROM id_mapping WHERE type='shared_drive' AND target_id=?", (tgt_id,)).fetchone()
    mig = _for_repair(auth, db, settings, person)
    try:
        inside = bool(row) and mig.target_admin.lower() in {_grantee(p)[1] for p in mig._members(tgt_id, mig.tgt)}
    except Exception as exc:      # noqa: BLE001 - deleted, or nobody can say who is in it
        log.warning("cannot read who is in %s; nothing is repaired in it: %s", tgt_id, str(exc)[:200])
        return False
    return inside and (asked or not mig._worked_in(row[0], row[1], tgt_id))


def follow(auth: AuthManager, db: MigrationDB, settings: Settings, drives: set[str]) -> dict:
    """A catch-up of these old shared drives alone."""
    stats: dict = {}
    for mig in migrators(auth, db, settings, True):
        for drive in mig.list_source_drives(True):
            if drive["id"] in drives:
                mig._safe_migrate_one(drive)
        stats = {k: stats.get(k, 0) + n for k, n in mig.stats.items()}
    return stats


def let_in(auth: AuthManager, db: MigrationDB, settings: Settings, person: str, drive: str) -> int:
    """Put back who is in this old shared drive and not in the new one, or has another role there. Takes nobody out."""
    mig = _for_repair(auth, db, settings, ours(auth, db, settings).get(drive, person))
    mig.delta = False      # as a full run does
    tgt_id, name = db.conn.execute("SELECT target_id, source_name FROM id_mapping WHERE type='shared_drive' AND source_id=?",
                                   (drive,)).fetchone()
    mig._sync_members(drive, tgt_id, name or "Shared drive")
    if mig.stats["failed"]:
        raise RuntimeError("somebody could not be let in again: the migration's report says who and why")
    return mig.stats["members"] + mig.stats["members_changed"]


class _As:
    """`auth`, opening somebody's Drive as another person, who is in the shared drive at hand: {(side, person): who instead}."""

    def __init__(self, auth: AuthManager, instead: dict):
        self._auth, self._instead = auth, instead

    def __getattr__(self, name):
        return getattr(self._auth, name)

    def source_drive(self, user: str, **kw):
        return self._auth.source_drive(self._instead.get(("source", user), user), **kw)

    def target_drive(self, user: str):
        return self._auth.target_drive(self._instead.get(("target", user), user))

    def api(self, tenant: str, name: str, user: str):
        return self._auth.api(tenant, name, self._instead.get((tenant, user), user))


class Inside:
    """Who can open what lies in the shared drives on `person`'s records.

    A shared drive stands there, with everything in it, under one person, mostly the administrator, who need not be in it. To
    whoever is not, Google says that nothing in it exists: the check called all of it deleted and compared none of it, and the
    repair could not read it (lesson 268). So the old drive is read as the engine reads it, as somebody who is in it."""

    def __init__(self, auth: AuthManager, db: MigrationDB, settings: Settings, person: str, target: str | None = None):
        self.auth, self.db, self.settings, self.person = auth, db, settings, person
        self.target = target or db.resolve_identity(person) or person
        self._any = db.conn.execute("SELECT 1 FROM id_mapping WHERE source_user=? AND type='shared_drive' LIMIT 1", (person,)).fetchone()
        self._old: dict[str, tuple] = {}
        self._at: dict[str, _As] = {}

    def drive_of(self, item: str) -> str | None:
        """The old shared drive an item of these records lies in."""
        row = self._any and self.db.conn.execute(
            "WITH RECURSIVE up(id) AS (SELECT parent_target_id FROM id_mapping WHERE source_user=:u AND source_id=:item "
            "AND type IN ('file','folder','shortcut') UNION SELECT m.parent_target_id FROM up CROSS JOIN id_mapping m "
            "WHERE m.target_id=up.id AND m.source_user=:u) "
            "SELECT d.source_id FROM up CROSS JOIN id_mapping d WHERE d.target_id=up.id AND d.type='shared_drive'",
            {"u": self.person, "item": item}).fetchone()
        return row[0] if row else None

    def old(self, drive: str) -> tuple[list[dict] | None, str]:
        """(its members, whom to read it as); no members once somebody there deleted it."""
        if drive not in self._old:
            people = [self.person]
            if getattr(self.settings, "source_auth", "admin") == "user":      # whoever brought it may have left it since
                import oauth_store
                people += [u for u in oauth_store.signed_in(self.settings.user_token_dir) if u != self.person]
            refused = None
            for who in people:
                mig = _for_repair(self.auth, self.db, self.settings, who)
                try:
                    members = mig._members(drive)
                except Exception as exc:      # noqa: BLE001 - only Google's own "there is no such drive" is taken for one
                    refused = refused or (None if status_of(exc) == 404 else exc)      # another of them may see it
                    continue
                readers = mig.readers(members)
                if not readers:
                    raise RuntimeError("there is nobody in the old shared drive whom it can be read as")
                self._old[drive] = members, readers[0]
                break
            else:
                if refused:
                    raise refused
                self._old[drive] = None, self.person
        return self._old[drive]

    def new(self, drive: str) -> tuple[list[dict] | None, str]:
        """The same of the new drive. Bitport's own account manages it until the approval and is not in it afterwards."""
        mig = _for_repair(self.auth, self.db, self.settings, self.person)
        try:
            members = mig._members(self.db.target_for_source_id(drive, ("shared_drive",)), mig.tgt)
        except Exception as exc:      # noqa: BLE001
            if status_of(exc) != 404:
                raise
            return None, self.settings.target_admin
        reader = new_reader(self.db, self.settings, members)
        if reader is None:
            raise RuntimeError("there is nobody in the new shared drive whom it can be read as")
        return members, reader

    def opened_as(self, old: str, new: str) -> _As:
        return _As(self.auth, {("source", self.person): old, ("target", self.target): new})

    def __call__(self, item: str):
        """`auth` to work on an item with: its old drive read as somebody who is in it, the new one written to as Bitport's own
        account, which made it."""
        drive = self.drive_of(item)
        if drive and drive not in self._at:
            self._at[drive] = self.opened_as(self.old(drive)[1], self.settings.target_admin)
        return self._at[drive] if drive else self.auth


def new_reader(db: MigrationDB, settings: Settings, members: list[dict]) -> str | None:
    """Whom to read a new shared drive with these members as: the best of them in the new Workspace, Bitport's account first."""
    own, domain = (settings.target_admin or "").lower(), "@" + (settings.target_domain or "").lower()
    known = {(r["target_email"] or "").lower() for r in db.all_identities()}
    return min(((_rank(p), who != own, who) for p in members if p.get("type") == "user"
                and ((who := (p.get("emailAddress") or "").lower()) in known or who.endswith(domain))), default=(None,))[-1]


def cleanup_staging_drives(auth: AuthManager, settings: Settings,
                          target_admin: str, apply: bool = False) -> dict:
    """Reclaim MIGRATION-STAGING-* drives the engine could not tear down.

    DriveMigrator deletes its own staging drive in a `finally`, but only when
    it is verifiably empty -- and a run that is killed outright never reaches
    that block at all. Worse, the drive's only organizers are the users it
    was staging for, so once those accounts are deleted the drive has no
    living member: it cannot be read, listed by name, or deleted by anybody.
    Found on a real tenant as 188 of 188 target shared drives, every single
    one an orphan, spanning nine days of runs.

    The target credential holds full drive scope (unlike the deliberately
    read-only source one), so the admin can add itself and reclaim them.

    Emptiness is re-checked with the admin's own eyes before anything is
    deleted, and a drive holding ANY file is left alone: those are files that
    were copied but never moved, and deleting the drive would destroy them.
    That is the same invariant _teardown_staging_drive protects.
    """
    tgt = auth.target_drive(target_admin)
    prefix = settings.staging_drive_prefix
    out = {"found": 0, "deleted": 0, "not_empty": 0, "failed": 0}

    drives, token = [], None
    while True:
        r = tgt.drives().list(pageSize=100, pageToken=token,
                              useDomainAdminAccess=True,
                              fields="nextPageToken,drives(id,name)").execute()
        drives += r.get("drives", [])
        token = r.get("nextPageToken")
        if not token:
            break

    staging = [d for d in drives if (d.get("name") or "").startswith(prefix)]
    for d in staging:
        name = d.get("name") or ""
        out["found"] += 1
        print(f"  [{out['found']}/{len(staging)}] {name}", flush=True)
        try:
            # Idempotent; "already exists" is the normal case.
            try:
                tgt.permissions().create(
                    fileId=d["id"], supportsAllDrives=True,
                    useDomainAdminAccess=True, sendNotificationEmail=False,
                    body={"type": "user", "role": "organizer",
                          "emailAddress": target_admin}).execute()
            except Exception:          # noqa: BLE001
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)

            left = tgt.files().list(
                corpora="drive", driveId=d["id"], includeItemsFromAllDrives=True,
                supportsAllDrives=True, pageSize=10,
                fields="files(id,name)").execute().get("files", [])
            if left:
                out["not_empty"] += 1
                log.warning("%s holds %d item(s) -- left in place (copied but "
                            "never moved; re-run the migration to finish them)",
                            name, len(left))
                continue
            if not apply:
                log.info("[DRY RUN] would delete empty staging drive %s", name)
                continue
            tgt.drives().delete(driveId=d["id"]).execute()
            out["deleted"] += 1
            log.info("deleted empty staging drive %s", name)
        except Exception as exc:       # noqa: BLE001 - one drive must not lose the rest
            out["failed"] += 1
            log.warning("could not reclaim %s: %s", name, str(exc)[:120])
    return out


def release_copying_admin(auth: AuthManager, db: MigrationDB, settings: Settings) -> list[str]:
    """At approval, the target admin leaves the migrated shared drives it holds only because it created them.

    Google makes a shared drive's creator its organizer, so each drive Bitport copies arrives with the target admin
    as an extra organizer: DM Plans kept info@i.infinexcreation.com, whose source account was never a member
    (infinexcreation.com, 26 Dec 2026; lesson 116). Where the admin's own source account was a member, its source
    role is put back instead. Nothing changes where no other organizer would be left or the members cannot be read.
    rejoin_copying_admin reverses it when the approval is taken back. One line per drive changed or kept."""
    admin = (getattr(settings, "target_admin", "") or "").lower()
    drives = db.conn.execute("SELECT source_user, source_id, target_id, source_name FROM id_mapping "
                             "WHERE type='shared_drive'").fetchall()
    if not (admin and drives):
        return []
    mig = SharedDriveMigrator(auth, db, settings, settings.source_admin, settings.target_admin)
    out = []
    for key, src_id, tgt_id, name in drives:
        name = name or tgt_id
        try:
            members = Inside(auth, db, settings, key).old(src_id)[0]
            if members is None:
                raise LookupError("the old drive is not there any more")
            source = {(db.resolve_identity(p["emailAddress"]) or p["emailAddress"]).lower(): p.get("role")
                      for p in members if p.get("type") == "user" and p.get("emailAddress")}
            target = mig._members(tgt_id, mig.tgt)
        except Exception as exc:      # noqa: BLE001 - one drive must not cost the rest
            out.append(f"{name}: kept {admin} (its members could not be read: {str(exc)[:80]})")
            continue
        mine = [p for p in target if (p.get("emailAddress") or "").lower() == admin]
        was = source.get(admin)
        if not mine or was == mine[0].get("role"):
            continue
        if not any(p.get("role") == "organizer" for p in target if p not in mine):
            out.append(f"{name}: kept {admin}, its only organizer")
            continue
        kw = {"fileId": tgt_id, "permissionId": mine[0]["id"], "supportsAllDrives": True,
              "useDomainAdminAccess": True}
        try:
            if was:
                mig.tgt.permissions().update(body={"role": was}, **kw).execute()
                out.append(f"{name}: {admin} set back to {was}, its role on the source")
            else:
                mig.tgt.permissions().delete(**kw).execute()
                out.append(f"{name}: {admin} removed, not a member on the source")
        except Exception as exc:      # noqa: BLE001
            out.append(f"{name}: {admin} not changed ({str(exc)[:80]})")
    return out


def rejoin_copying_admin(auth: AuthManager, db: MigrationDB, settings: Settings) -> list[str]:
    """An approval taken back: the target admin is organizer of each migrated shared drive again, because a re-run
    grants and copies into them as the admin. Undoes release_copying_admin; where it still is, nothing changes."""
    admin = getattr(settings, "target_admin", "") or ""
    if not admin:
        return []
    mig = SharedDriveMigrator(auth, db, settings, settings.source_admin, admin)
    out = []
    for tgt_id, name in db.conn.execute("SELECT target_id, source_name FROM id_mapping "
                                        "WHERE type='shared_drive'").fetchall():
        name = name or tgt_id
        kw = {"fileId": tgt_id, "supportsAllDrives": True, "useDomainAdminAccess": True}
        try:
            mine = [p for p in mig._members(tgt_id, mig.tgt) if (p.get("emailAddress") or "").lower() == admin.lower()]
            if mine and mine[0].get("role") == "organizer":
                continue
            if mine:
                mig.tgt.permissions().update(permissionId=mine[0]["id"], body={"role": "organizer"}, **kw).execute()
            else:
                mig.tgt.permissions().create(sendNotificationEmail=False, body={
                    "type": "user", "role": "organizer", "emailAddress": admin}, **kw).execute()
            out.append(f"{name}: {admin} is its organizer again")
        except Exception as exc:      # noqa: BLE001 - one drive must not cost the rest
            out.append(f"{name}: {admin} could not rejoin ({str(exc)[:80]})")
    return out


def for_account(account_id: int, fn) -> list[str]:
    """release_copying_admin or rejoin_copying_admin on one account's own ledger and keys."""
    st = Settings(account_id=account_id)
    if not os.path.isfile(st.db_path):
        return []
    db = MigrationDB(st.db_path)
    try:
        return fn(AuthManager(st), db, st)
    finally:
        db.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Migrate Shared Drives.")
    ap.add_argument("--inventory", action="store_true",
                    help="count without copying anything")
    ap.add_argument("--migrate", action="store_true")
    ap.add_argument("--cleanup-staging", action="store_true",
                    help="delete leftover MIGRATION-STAGING-* drives on the "
                         "TARGET that the engine could not tear down. Only "
                         "ones verifiably empty; add --apply to really do it.")
    ap.add_argument("--apply", action="store_true",
                    help="with --cleanup-staging, actually delete (default "
                         "is a dry run)")
    ap.add_argument("--all-drives", action="store_true",
                    help="every shared drive in the tenant, via domain admin "
                         "access (otherwise only the admin's own memberships)")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    settings = Settings()
    db = MigrationDB(settings.db_path)
    auth = AuthManager(settings)
    migs = migrators(auth, db, settings) if settings.target_admin else []
    if not any(m.admin_user for m in migs):
        print("Nobody to read the old shared drives as, or the new Workspace is not connected.")
        return 1

    if args.cleanup_staging:
        r = cleanup_staging_drives(auth, settings, settings.target_admin,
                                   apply=args.apply)
        print(f"staging drives found={r['found']} deleted={r['deleted']} "
              f"not_empty={r['not_empty']} failed={r['failed']}")
        if not args.apply:
            print("  (dry run -- re-run with --apply to delete)")
        return 1 if r["failed"] else 0

    if args.inventory or not args.migrate:
        drives = [(mig, d) for mig in migs for d in mig.list_source_drives(args.all_drives)]
        grand = {"files": 0, "folders": 0, "bytes": 0}
        print(f"{len(drives)} shared drive(s)\n")
        for i, (mig, d) in enumerate(drives, 1):
            name = d.get("name") or "?"
            print(f"  [{i}/{len(drives)}]", end="", flush=True)
            reader = mig.reader_for(d["id"], name)
            if reader is None:
                print(f"  {name[:46]:48} {'unreadable':>7}  (no member to read it as)")
                continue
            try:
                t = mig.count_drive(d["id"], reader)
            except Exception as exc:      # noqa: BLE001
                # One drive must not cost the whole inventory. This crashed
                # the entire run before: 403 teamDriveMembershipRequired on
                # drive 3 of 3 and not a single count was printed.
                print(f"  {name[:46]:48} {'FAILED':>7}  {str(exc)[:60]}")
                continue
            for k in grand:
                grand[k] += t[k]
            print(f"  {d.get('name', '?')[:46]:48} "
                  f"{t['files']:>7,} files  {t['bytes'] / 1e9:>8.2f} GB")
        print(f"\n  {'TOTAL':48} {grand['files']:>7,} files  "
              f"{grand['bytes'] / 1e9:>8.2f} GB")
        if not args.all_drives:
            print("\n  Only drives visible to SOURCE_ADMIN. Re-run with "
                  "--all-drives for the whole tenant.")
        return 0

    stats = {}
    for mig in migs:
        stats = {k: stats.get(k, 0) + n for k, n in mig.migrate_all(args.all_drives).items()}
    print(f"\ndrives={stats['drives']} members={stats['members']} "
          f"files={stats['files']} folders={stats['folders']} "
          f"skipped={stats['skipped']} failed={stats['failed']} "
          f"unmapped_members={stats['unmapped_members']} "
          f"external_members={stats['external_members']} "
          f"unreadable={stats['unreadable']}")
    return 1 if stats["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
