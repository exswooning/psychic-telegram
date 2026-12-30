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
(`reader_for`), or as a person in one of its member groups (`readers`), which
needs no write and no new scope. A drive nobody can read is reported and
skipped, not fatal.

    python3 shared_drives.py --inventory --all-drives
    python3 shared_drives.py --migrate --all-drives
"""

from __future__ import annotations

import failpoints
import argparse
import logging
import os
import sys
import threading
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from auth import AuthManager            # noqa: E402
from config import Settings             # noqa: E402
from db import MigrationDB              # noqa: E402
from drive_engine import DriveMigrator  # noqa: E402
from resilience import DailyQuotaGuard  # noqa: E402

log = logging.getLogger("shared_drives")

# Drive-level roles, most privileged first. Order matters on restore: a drive
# must regain an organizer before anything else, or it arrives unadministrable.
ROLE_ORDER = ["organizer", "fileOrganizer", "writer", "commenter", "reader"]


class SharedDriveMigrator:
    def __init__(self, auth: AuthManager, db: MigrationDB, settings: Settings,
                 admin_user: str, target_admin: str):
        self.auth = auth
        self.db = db
        self.settings = settings
        self.admin_user = admin_user
        self.target_admin = target_admin
        self.stats = {"drives": 0, "members": 0, "files": 0, "folders": 0,
                      "skipped": 0, "failed": 0, "unmapped_members": 0,
                      "unreadable": 0, "external_members": 0,
                      "members_present": 0}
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
        """Adminless: Bitport acts only as people who signed in (no delegation to anyone else)."""
        if not self._adminless():
            return True
        import oauth_store
        return email.lower() in {u.lower() for u in oauth_store.signed_in(self.settings.user_token_dir)}

    def _retry(self, fn, label: str):
        from resilience import retry_on_google_error
        return retry_on_google_error(max_retries=self.settings.max_retries, base_delay=self.settings.base_backoff,
                                     max_delay=self.settings.max_backoff, label=label)(fn)()

    # -- reading -------------------------------------------------------------
    def list_source_drives(self, all_drives: bool) -> list[dict]:
        out, token = [], None
        while True:
            kw = {"pageSize": 100, "pageToken": token,
                  "fields": "nextPageToken,drives(id,name,createdTime)"}
            if all_drives and not self._adminless():
                kw["useDomainAdminAccess"] = True
            resp = self._retry(lambda kw=kw: self.src.drives().list(**kw).execute(), "drive.drives.list")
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
                    and m.get("email") and self._own(m["email"])]
        return list(dict.fromkeys(out))

    def readers(self, members: list[dict]) -> list[str]:
        """Whom Bitport can read a drive with these members as, best first. Writes nothing.

        The admin where it is a member (fewer impersonations, and the access least likely to be revoked), then this
        tenant's own members by role, then people in its groups. Somebody outside comes last: kept only because an
        unmapped person on a second domain of this tenant looks the same."""
        users = sorted((p for p in members if p.get("type") == "user" and p.get("emailAddress")
                        and self._can_act(p["emailAddress"])),
                       key=lambda p: ROLE_ORDER.index(p["role"]) if p.get("role") in ROLE_ORDER else len(ROLE_ORDER))
        emails = [p["emailAddress"] for p in users]
        if any(e.lower() == self.admin_user.lower() for e in emails):
            return [self.admin_user]
        if self._adminless():
            # Listed without admin access, so whoever listed the drive is in it, through a group if not by name.
            return emails or ([self.admin_user] if self._can_act(self.admin_user) else [])
        own = [e for e in emails if self._own(e)]
        return own or self._group_people(members) + emails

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
            self.db.log_audit(self.admin_user, drive_id, "shared_drive", "FAILED",
                              f"{name}: its members could not be listed, so nothing was copied: {str(exc)[:200]}")
            return None
        people = self.readers(members)
        if not people:
            self.db.log_audit(self.admin_user, drive_id, "shared_drive",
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
        while True:
            resp = self._retry(lambda t=token: (svc or self.src).permissions().list(
                fileId=drive_id, supportsAllDrives=True,
                useDomainAdminAccess=not self._adminless(), pageSize=100, pageToken=t,
                fields=("nextPageToken,permissions(id,type,role,"
                        "emailAddress,domain)")).execute(), "drive.members.list")
            out.extend(resp.get("permissions", []))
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
            self.db.log_audit(self.admin_user, drive.get("id") or "?",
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

        existing = self.db.get_target_id(self.admin_user, src_id, "shared_drive")
        if existing:
            tgt_id = existing
            self._bump("skipped", 1)
        elif self.settings.dry_run:
            log.info("[DRY RUN] would create shared drive %r", name)
            self._bump("drives", 1)
            return
        else:
            try:
                tgt_id = self._create_target_drive(src_id, name)
            except Exception as exc:  # noqa: BLE001
                self.db.log_audit(self.admin_user, src_id, "shared_drive",
                                  "FAILED", str(exc))
                self._bump("failed", 1)
                return
            self.db.record_mapping(self.admin_user, src_id, tgt_id,
                                   "shared_drive", source_name=name)
            self._bump("drives", 1)

        # An earlier pass's "nobody could read it" or refused listing is settled: the gate reads it (lesson 167).
        if (self.db.get_audit(self.admin_user, src_id, "shared_drive") or {"status": "SUCCESS"})["status"] != "SUCCESS":
            self.db.log_audit(self.admin_user, src_id, "shared_drive", "SUCCESS", f"{name}: read and being copied")

        # Members before files: an interrupted run must not leave a drive that
        # nobody on the target can administer.
        self._sync_members(src_id, tgt_id, name)
        self._copy_contents(src_id, tgt_id, name, reader)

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

    def _sync_members(self, src_id: str, tgt_id: str, name: str) -> None:
        try:
            members = self._members(src_id)
        except Exception as exc:  # noqa: BLE001
            self.db.log_audit(self.admin_user, src_id, "shared_drive_member",
                              "FAILED", f"could not list members: {exc}")
            self._bump("failed", 1)
            return
        # Listed this time: an earlier run's "could not list members" sat under the drive's id, a key no member
        # row ever writes, and read as a failure for good (lesson 121). Same key, so this row replaces it.
        earlier = self.db.get_audit(self.admin_user, src_id, "shared_drive_member")
        if earlier is not None and earlier["status"] == "FAILED" and not self.settings.dry_run:
            self.db.log_audit(self.admin_user, src_id, "shared_drive_member", "SUCCESS", f"members of {name} listed")

        members.sort(key=lambda p: ROLE_ORDER.index(p.get("role"))
                     if p.get("role") in ROLE_ORDER else len(ROLE_ORDER))
        # Who already holds which role on the target, read once. Re-granting
        # every member of an already-mapped drive was ~99% of every
        # whole-tenant run's shared-drive step: measured live, ~300 creates and
        # 2.5-3.5 min per drive against 2.5 s for its content walk -- 36 min
        # for 20 drives that were already fully migrated. A list is ~3 calls.
        try:
            present = {((m.get("emailAddress") or m.get("domain") or "").lower(), m.get("role"))
                       for m in self._members(tgt_id, self.tgt)}
        except Exception:      # noqa: BLE001 - unknown means grant as before
            present = set()
        for p in members:
            if p.get("type") != "user":
                self._grant_non_user(p, src_id, tgt_id, name, present)
                continue
            email = (p.get("emailAddress") or "").lower()
            if not email:
                # Same guard drive_engine._sync_acls has for per-file grants: a
                # member with no address is a deleted account's leftover. It fell
                # into the external branch below, was granted to "", and sat as
                # the run's last FAILED row (SEEDED-SD-3, a reader) under an
                # empty key nobody could trace.
                self.db.log_audit(self.admin_user, f"{src_id}:{p.get('id') or '(no-email)'}",
                                  "shared_drive_member", "SKIPPED_UNMAPPED_IDENTITY",
                                  f"member has no emailAddress (likely a deleted account); "
                                  f"role={p.get('role')} on {name}")
                self._bump("skipped", 1)
                continue
            mapped = self.db.resolve_identity(email)
            if mapped:
                grantee = mapped
            elif email.split("@")[-1] == (self.settings.source_domain or "").lower():
                # Someone in the source domain with no target account: they
                # are not migrating, so there is nobody to grant this to.
                self.db.log_audit(
                    self.admin_user, p.get("emailAddress") or "?",
                    "shared_drive_member", "SKIPPED_UNMAPPED_IDENTITY",
                    f"no target account; role={p.get('role')} lost on {name}")
                self._bump("unmapped_members", 1)
                continue
            else:
                # An EXTERNAL member -- a partner, a contractor, a personal
                # account. They are not in identity_map and never will be,
                # because they are not part of this migration. Their address
                # is equally valid on the target, so it carries over as-is.
                #
                # drive_engine._sync_acls has always done this for per-file
                # grants. Doing the opposite here meant an external
                # collaborator kept their grants on individual files inside a
                # shared drive and silently lost their membership OF it --
                # the access that actually cascades.
                grantee = email
                self._bump("external_members", 1)
            if (grantee.lower(), p.get("role", "reader")) in present:
                self._bump("members_present", 1)
                self._supersede_skip(p, grantee, name)
                self._clear_member_failure(src_id, grantee, name)
                continue
            if self.settings.dry_run:
                self._bump("members", 1)
                continue
            try:
                self._retry(lambda: self.tgt.permissions().create(
                    fileId=tgt_id, supportsAllDrives=True,
                    sendNotificationEmail=False,
                    body={"type": "user", "role": p.get("role", "reader"),
                          "emailAddress": grantee}).execute(), "drive.members.create")
            except Exception as exc:  # noqa: BLE001
                if "already" in str(exc).lower():
                    continue
                # Under this drive: keyed by the person alone, their next drive's success hid it (lesson 165).
                self.db.log_audit(self.admin_user, f"{src_id}:{grantee}",
                                  "shared_drive_member", "FAILED", f"{p.get('role', 'reader')} on {name}: {exc}")
                self._bump("failed", 1)
                continue
            # Audited, not just counted. Only failures and skips were recorded
            # before, so a restored drive-level role left no trace at all --
            # nothing could answer "who got organizer on this drive, and when"
            # after the run, and the UI's member count read 0 on a migration
            # that had just restored eleven of them.
            self.db.log_audit(self.admin_user, grantee, "shared_drive_member",
                              "SUCCESS", f"{p.get('role', 'reader')} on {name}")
            self._bump("members", 1)
            self._supersede_skip(p, grantee, name)
            self._clear_member_failure(src_id, grantee, name)

    def _clear_member_failure(self, src_id: str, grantee: str, name: str) -> None:
        row = self.db.get_audit(self.admin_user, f"{src_id}:{grantee}", "shared_drive_member")
        if row and row["status"] == "FAILED" and not self.settings.dry_run:
            self.db.log_audit(self.admin_user, f"{src_id}:{grantee}", "shared_drive_member", "SUCCESS", f"on {name}")

    def _non_user_body(self, p: dict) -> tuple[dict | None, str]:
        """The target's grant for a group or domain member of a source drive, or why there is none. A domain member
        of the source's own domain becomes the target's domain; another domain stays as it is. A group of the source's
        domain is the group migrated for it (groups_engine's mapping); another domain's group stays as it is, like an
        external person."""
        kind, role = p.get("type"), p.get("role", "reader")
        src_dom = (self.settings.source_domain or "").lower()
        if kind == "domain" and p.get("domain"):
            dom = p["domain"].lower()
            return {"type": "domain", "role": role, "domain": self.settings.target_domain if dom == src_dom else dom}, ""
        if kind == "group" and p.get("emailAddress"):
            email = p["emailAddress"].lower()
            if email.split("@")[-1] != src_dom:
                return {"type": "group", "role": role, "emailAddress": email}, ""
            row = self.db.conn.execute("SELECT target_id FROM id_mapping WHERE type='group' AND lower(source_id)=?",
                                       (email,)).fetchone()
            if row:
                return {"type": "group", "role": role, "emailAddress": row[0]}, ""
            return None, f"group {email} is not on the target yet (groups are migrated first)"
        return None, f"type={kind}"

    def _grant_non_user(self, p: dict, src_id: str, tgt_id: str, name: str, present: set) -> None:
        """A group or domain member, carried where the target has it (was always SKIPPED_NOT_A_USER)."""
        key = f"{src_id}:{p.get('type')}:{(p.get('emailAddress') or p.get('domain') or '').lower()}"
        body, why = self._non_user_body(p)
        if body is None:
            self.db.log_audit(self.admin_user, key, "shared_drive_member", "SKIPPED_NOT_A_USER",
                              f"{why}; role={p.get('role')} on {name}")
            self._bump("skipped", 1)
            return
        who = body.get("emailAddress") or body.get("domain")
        if (who.lower(), body["role"]) in present:
            self._bump("members_present", 1)
            return
        if self.settings.dry_run:
            self._bump("members", 1)
            return
        try:
            self.tgt.permissions().create(fileId=tgt_id, supportsAllDrives=True, sendNotificationEmail=False,
                                          body=body).execute()
        except Exception as exc:  # noqa: BLE001
            if "already" in str(exc).lower():
                return
            self.db.log_audit(self.admin_user, key, "shared_drive_member", "FAILED",
                              f"{body['type']} {who}: {str(exc)[:200]}")
            self._bump("failed", 1)
            return
        self.db.log_audit(self.admin_user, key, "shared_drive_member", "SUCCESS",
                          f"{body['role']} on {name} for the {body['type']} {who}")
        self._bump("members", 1)

    def _supersede_skip(self, p: dict, grantee: str, name: str) -> None:
        """A member skipped while they had no target account, holding the role now: the skip no longer stands.
        infinexcreation.com (26 Dec 2026): the first run, before the user map, skipped rohanbhandari@ as DM Plans'
        organizer; the rerun granted it, and the skip stayed, read as "a sharing grant to a deleted account"
        (lesson 117). Same key as the skip, so this row replaces it."""
        key = p.get("emailAddress") or ""
        if key and self.db.conn.execute(
                "SELECT 1 FROM audit_log WHERE source_user=? AND item_id=? AND item_type='shared_drive_member' "
                "AND status='SKIPPED_UNMAPPED_IDENTITY'", (self.admin_user, key)).fetchone():
            self.db.log_audit(self.admin_user, key, "shared_drive_member", "SUCCESS",
                              f"{p.get('role', 'reader')} on {name} as {grantee}, once their account existed")

    def _copy_contents(self, src_id: str, tgt_id: str, name: str,
                       reader: str | None = None) -> None:
        """Hand the tree to the engine that already knows how to copy one."""
        quota = DailyQuotaGuard(self.db, self.target_admin,
                                self.settings.effective_upload_cap())
        engine = DriveMigrator(self.auth, self.db, self.settings,
                               self.admin_user, self.target_admin, quota)
        engine.shared_drive = src_id
        engine.target_drive_id = tgt_id
        # Read as the member, but keep source_user=admin_user so the ledger
        # keys stay stable: which member happens to be readable can change
        # between runs, and a moving key would re-copy the whole drive
        # instead of resuming it. A name, not a client: a client built here
        # belongs to this thread, and the engine's file pool would share it.
        engine.reader = reader or self.admin_user
        engine.copiers = self.copiers_for(
            src_id, managers_only=self.settings.transfer_mode == "move") or [engine.reader]
        try:
            result = engine.run()
        except Exception as exc:  # noqa: BLE001 - one drive must not lose the rest
            # log.exception, not str(exc). The first real run of this module
            # failed with "Error binding parameter 1 - probably unsupported
            # type" -- a sqlite3 InterfaceError raised somewhere inside a
            # full tree walk -- and the one-line message recorded here was
            # the only trace of it. A bare str() on an exception from
            # arbitrarily deep code names the symptom and hides the site,
            # which turns a five-minute fix into a bisect.
            log.exception("[%s] shared drive %r contents failed", name, src_id)
            self.db.log_audit(self.admin_user, src_id, "shared_drive",
                              "FAILED", f"contents: {type(exc).__name__}: {exc}")
            self._bump("failed", 1)
            return
        self._bump("files", result.get("files", 0))
        self._bump("folders", result.get("folders", 0))
        self._bump("failed", result.get("failed", 0))
        self.db.log_audit(self.admin_user, src_id, "shared_drive", "SUCCESS",
                          f"{result.get('files', 0)} file(s) in {name}")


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
    drives = db.conn.execute("SELECT source_id, target_id, source_name FROM id_mapping "
                             "WHERE type='shared_drive'").fetchall()
    if not (admin and drives):
        return []
    if getattr(settings, "source_auth", "admin") == "user":
        # ponytail: an adminless source's members are read as a signed-in member, not wired here; add it when an
        # adminless migration wants its drives released.
        return [f"{len(drives)} shared drive(s) keep {admin}: an adminless migration"]
    mig = SharedDriveMigrator(auth, db, settings, settings.source_admin, settings.target_admin)
    out = []
    for src_id, tgt_id, name in drives:
        name = name or tgt_id
        try:
            source = {(db.resolve_identity(p["emailAddress"]) or p["emailAddress"]).lower(): p.get("role")
                      for p in mig._members(src_id) if p.get("type") == "user" and p.get("emailAddress")}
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
    if not admin or getattr(settings, "source_auth", "admin") == "user":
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
    if not settings.source_admin or not settings.target_admin:
        print("SOURCE_ADMIN and TARGET_ADMIN must both be set.")
        return 1

    mig = SharedDriveMigrator(auth, db, settings, settings.source_admin,
                              settings.target_admin)

    if args.cleanup_staging:
        r = cleanup_staging_drives(auth, settings, settings.target_admin,
                                   apply=args.apply)
        print(f"staging drives found={r['found']} deleted={r['deleted']} "
              f"not_empty={r['not_empty']} failed={r['failed']}")
        if not args.apply:
            print("  (dry run -- re-run with --apply to delete)")
        return 1 if r["failed"] else 0

    if args.inventory or not args.migrate:
        drives = mig.list_source_drives(args.all_drives)
        grand = {"files": 0, "folders": 0, "bytes": 0}
        print(f"{len(drives)} shared drive(s)\n")
        for i, d in enumerate(drives, 1):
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

    stats = mig.migrate_all(args.all_drives)
    print(f"\ndrives={stats['drives']} members={stats['members']} "
          f"files={stats['files']} folders={stats['folders']} "
          f"skipped={stats['skipped']} failed={stats['failed']} "
          f"unmapped_members={stats['unmapped_members']} "
          f"external_members={stats['external_members']} "
          f"unreadable={stats['unreadable']}")
    return 1 if stats["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
