"""
drive_engine.py
================
Module 3 + 6: recursive Drive mirror, binary/native transfer, ACL translation,
and the delta (incremental) pass.

Idempotency
-----------
Every write is preceded by an `id_mapping` lookup. A folder or file that
already has a target mapping is never recreated — on a non-delta rerun it is
counted `skipped`; on a delta rerun its source `modifiedTime` is compared
against the last-synced value and it is only re-uploaded (via `files.update`,
in place, so the target file id and its ACLs survive) if it actually changed.

Shortcuts are two-pass by design: a shortcut can appear in a directory listing
before its target file has been created on the target (Drive sorts
alphabetically, not by dependency order), so every shortcut is deferred to a
fixup pass that runs after the rest of the tree has been mirrored.
"""

from __future__ import annotations

import concurrent.futures as futures
import contextlib
import contextvars
import errno
import shutil
import json
import logging
import os
import re
import threading
import time
import uuid

from datetime import datetime, timedelta, timezone

import failpoints
import metrics

from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload, MediaUpload  # noqa: F401

DOC_RTF_FOR = "application/vnd.google-apps.document"
from account_in_use import content_written, copy_edited, keeps, settled, versions
from config import (EXPORT_MIME_MAP, FOLDER_MIME, HANDED_OVER, MOVE_PENDING, OVER_DAILY_CAP, OWED_GRANT, PLACE_PENDING, no_copy,
                    SHORTCUT_MIME, STAGING_MODES, WITH_A_COLLEAGUE, Settings)
from db import DRIVE_ITEM_TYPES
from sample_budget import Budget
from pagination import every_permission, next_page_token
from people_left import ended_there
from verification_reads import status_of, until_gone
from resilience import (AdaptiveRateLimiter, DailyQuotaGuard, PermanentAPIError,
                        QuotaExhausted, RateLimiter, retry_on_google_error,
                        shutdown_requested)

log = logging.getLogger(__name__)

LARGE_UPLOAD_THRESHOLD = 5 * 1024 * 1024  # switch to resumable above this size
# One source read and one upload request per chunk of a file streamed through this
# host (_upload_streamed); Google wants upload chunks in multiples of 256 KiB.
STREAM_CHUNK = 64 * 1024 * 1024


class _RangedUpload(MediaUpload):
    """A source file as an upload body, read by byte range one chunk at a time. Answers
    getbytes and has no stream on purpose: handed a stream, the client wraps it for
    http.client, which reads a body 8 KB at a time -- here one ranged GET per 8 KB."""

    def __init__(self, fetch, size: int, mimetype: str):
        self._fetch, self._size, self._mimetype = fetch, size, mimetype

    def chunksize(self):
        return STREAM_CHUNK

    def mimetype(self):
        return self._mimetype

    def size(self):
        return self._size

    def resumable(self):
        return True

    def getbytes(self, begin, length):
        end = min(self._size, begin + length) - 1
        return self._fetch(begin, end) if end >= begin else b""

# files.list's own maximum. It was 200, so a big folder cost five round trips
# where one would do; the fields asked for are what bound the response, not this.
LIST_PAGE_SIZE = 1000

# What the walk reads about every item. createdTime was already written on
# create but never read, so it was never actually carried; the rest were not
# read at all, so a star, a folder colour, a custom property, a download ban or
# a lock simply did not exist on the target.
ITEM_FIELDS = ("id,name,mimeType,parents,modifiedTime,createdTime,size,md5Checksum,"
               "shared,capabilities(canDownload,canListChildren),shortcutDetails,description,starred,"
               "folderColorRgb,properties,copyRequiresWriterPermission,downloadRestrictions(itemDownloadRestriction),writersCanShare,"
               "contentRestrictions,hasAugmentedPermissions,inheritedPermissionsDisabled")
# What an outsider's share into a user needs for the client's report: the user's role and a link.
SHARED_FIELDS = (ITEM_FIELDS.replace("canListChildren)", "canListChildren,canEdit,canComment)")
                 + ",webViewLink")

# Writable metadata carried only when it differs from Drive's own default, so a
# plain item's writes are exactly what they were before.
_CARRIED_DEFAULTS = {"starred": False, "copyRequiresWriterPermission": False,
                     "writersCanShare": True}


def handed_to(f: dict, person: str, domain: str | None) -> str | None:
    """The colleague who owns what was migrated as `person`'s: handed to them in the old Workspace since."""
    owner = next((o.get("emailAddress") or "" for o in f.get("owners") or []), "").lower()
    return owner if domain and owner.endswith("@" + domain.lower()) and owner != person.lower() else None


def shares_since(perms: list[dict], person: str, domain: str | None) -> list[dict]:
    """An item's shares as its copy has them. Of one that `person` handed to a colleague since, the copy stays `person`'s
    and its new owner may edit it (DriveMigrator._follow_handed_over)."""
    if not handed_to({"owners": [p for p in perms if p.get("role") == "owner"]}, person, domain):
        return perms
    return [{**p, "role": "writer", "permissionDetails": []} if p.get("role") == "owner" else p for p in perms
            if (p.get("emailAddress") or "").lower() != person.lower()]


def closed_to(f: dict) -> tuple[bool, bool]:
    """(its viewers, its editors too) may not download, print or copy a file, by the file's own setting. In a shared drive
    with such a ban `copyRequiresWriterPermission` says so of every file in it, and each copy got a ban of its own (270)."""
    own = (f.get("downloadRestrictions") or {}).get("itemDownloadRestriction")
    if own is None:
        return bool(f.get("copyRequiresWriterPermission")), False
    editors = bool(own.get("restrictedForWriters"))
    return editors or bool(own.get("restrictedForReaders")), editors


def carried_metadata(item: dict) -> dict:
    """The item's own writable metadata, to set as the TARGET user. starred is
    per user, so it can never ride on the source user's copy call."""
    out = {k: item[k] for k, default in _CARRIED_DEFAULTS.items()
           if k in item and item[k] != default and (k != "copyRequiresWriterPermission" or closed_to(item)[0])}
    if item.get("description"):      # here for every way a copy is made: an imported Doc, a rebuilt Form and a folder lost it
        out["description"] = item["description"]
    if item.get("properties"):
        out["properties"] = item["properties"]
    if item.get("mimeType") == FOLDER_MIME and item.get("folderColorRgb"):
        out["folderColorRgb"] = item["folderColorRgb"]
    if item.get("_bitport_source_user") and item.get("id"):
        out["appProperties"] = {"bitportSourceId": item["id"], "bitportSourceUser": item["_bitport_source_user"]}
    return out


# What a person sees of an item besides its name, place and content, each with Drive's own default: compared by a
# catch-up, which used to leave them as they were on the day of the first copy (lesson 230). A folder nobody gave a colour
# reads grey (infinexcreation.com, 1 Jan 2027).
_LOOKS = {**_CARRIED_DEFAULTS, "downloadRestrictions": False, "description": "", "folderColorRgb": "#8f8f8f"}
# Two of them Drive keeps for each person, not for the item: "If you change any colors, it only applies to your version of
# Drive" (support.google.com/drive/answer/2375091). Their own items bring them along; the rest is repair.carry_marks' (269).
PERSONAL = ("starred", "folderColorRgb")
ITEM_KIND = {FOLDER_MIME: "folder", SHORTCUT_MIME: "shortcut"}      # anything else is a "file" in the ledger


def _looks(f: dict) -> dict:
    f = {**f, **dict(zip(("copyRequiresWriterPermission", "downloadRestrictions"), closed_to(f)))}
    return {k: f.get(k, default) or default if k != "writersCanShare" else f.get(k) is not False for k, default in _LOOKS.items()
            if (k != "folderColorRgb" or f.get("mimeType") == FOLDER_MIME and f.get(k))
            and (f.get("mimeType") != SHORTCUT_MIME or k in ("starred", "description"))}      # the rest is what it points at


def _as_written(looks: dict, item: dict) -> dict:
    """These settings as an update takes them: Google wants the download ban in one of its two forms, never in both."""
    if "downloadRestrictions" not in looks:
        return looks
    viewers, editors = closed_to(item)
    return {**{k: v for k, v in looks.items() if k != "copyRequiresWriterPermission"}, "downloadRestrictions": {
        "itemDownloadRestriction": {"restrictedForReaders": viewers, "restrictedForWriters": editors}}}


def marks(f: dict) -> dict:
    """{PERSONAL: value} of an item, as whoever asked Google for it sees it."""
    return {k: v for k, v in _looks(f).items() if k in PERSONAL and v != _LOOKS[k]}


# The same settings as the one-to-one check names them when the old item has one and its copy has not.
SETTING_TEXT = {"starred": "the star", "description": "the description", "folderColorRgb": "the folder colour",
                "copyRequiresWriterPermission": "viewers may not download, print or copy it",
                "downloadRestrictions": "editors may not download, print or copy it",
                "writersCanShare": "editors may not share it", "lock": "locked against changes",
                "inheritedPermissionsDisabled": "only chosen people may open it"}
CLOSED_THERE = "whoever its folder lets in may open it"


def lost_settings(src: dict, tgt: dict) -> dict:
    """{setting: its value} for what the old item has and its copy has not (lesson 263). What only the copy has, somebody
    in the new Workspace gave it; not so a folder closed there alone: that took the access of whom its folder lets in (267).
    In a shared drive a star and a folder's colour are those of whoever read it, and not the drive's."""
    have = _looks(tgt)
    out = {k: v for k, v in _looks(src).items()
           if v not in (_LOOKS[k], have.get(k, _LOOKS[k])) and not (k in PERSONAL and src.get("driveId"))}
    if read_only_lock(src) and not read_only_lock(tgt):
        out["lock"] = read_only_lock(src)
    limited = bool(src.get("inheritedPermissionsDisabled"))
    if src.get("mimeType") == FOLDER_MIME and limited != bool(tgt.get("inheritedPermissionsDisabled")):
        out["inheritedPermissionsDisabled"] = limited
    return out


def setting_diffs(src: dict, tgt: dict) -> list[str]:
    return [f"setting not carried: {CLOSED_THERE if (k, v) == ('inheritedPermissionsDisabled', False) else SETTING_TEXT[k]}"
            for k, v in lost_settings(src, tgt).items()]


CARRIED_KEYS = tuple(_CARRIED_DEFAULTS) + ("downloadRestrictions", "properties", "folderColorRgb", "createdTime", "appProperties")


# The item a Drive worker thread is on, so a dropped setting is recorded against it (each thread has
# its own context). Set by DriveMigrator at the start of every file and folder.
_CURRENT_ITEM: contextvars.ContextVar = contextvars.ContextVar("bitport_current_item", default=None)


def _record_dropped(keys: list, exc) -> None:
    """A setting the target refused is recorded, not only logged: ss@'s move dropped writersCanShare
    and appProperties silently on 9 Nov 2026, found only by reading the log."""
    cur = _CURRENT_ITEM.get()
    if not cur:
        return
    migrator, item = cur
    try:
        migrator.db.log_audit(migrator.source_user, item["id"], "carried", "CARRIED_DROPPED",
                              f"{','.join(keys)}: {str(exc)[:200]}")
    except Exception:      # noqa: BLE001 - the record must never cost the file
        log.debug("could not record dropped settings", exc_info=True)


def with_carried_fallback(send, body: dict):
    """send(body); if Drive refuses it while the body carries metadata beyond what
    was always sent, once more without that metadata. Carrying a star or a
    creation date must never cost the file itself."""
    try:
        return send(body)
    except PermanentAPIError as exc:
        extra = [k for k in CARRIED_KEYS if k in body]
        if not extra or not (re.search(r"(?:HTTP|HttpError)\s+400\b", str(exc)) or "downloadRestrictions" in extra
                             or "teamDrivesSharingRestrictionNotAllowed" in str(exc)):
            raise
        log.warning("Drive refused a write carrying %s (%s); retrying without them",
                    ",".join(extra), exc)
        _record_dropped(extra, exc)
        return send({k: v for k, v in body.items() if k not in extra})


def read_only_lock(item: dict) -> dict | None:
    """The source item's lock (a readOnly content restriction), or None."""
    for r in item.get("contentRestrictions") or []:
        if r.get("readOnly"):
            return {"readOnly": True, "reason": r.get("reason") or ""}
    return None


# The native types a server-side copy keeps native, and the API that edits each.
_NATIVE_KIND = {"application/vnd.google-apps.document": "docs",
                "application/vnd.google-apps.spreadsheet": "sheets",
                "application/vnd.google-apps.presentation": "slides"}

# Google's published per-minute quotas for each native app's API: (per user, per
# project) for reads and for writes. Paced at 90% of each. Live, an unpaced rewrite of
# 270 spreadsheets drew 429 RESOURCE_EXHAUSTED on the first one and burned a minute of
# retries per file after.
NATIVE_QUOTA_PER_MIN = {"sheets": {"read": (60, 300), "write": (60, 300)},
                        "docs": {"read": (300, 3000), "write": (60, 600)},
                        "slides": {"read": (600, 3000), "write": (60, 600)}}
_NATIVE_PROJECT: dict = {}
_NATIVE_PROJECT_LOCK = threading.Lock()


def _native_rate(kind: str, op: str, scope: int) -> float:
    return 0.9 * NATIVE_QUOTA_PER_MIN[kind][op][scope] / 60


def _native_project_limiter(kind: str, op: str) -> RateLimiter:
    """One per (API, read|write) for the whole process: a project's quota is shared by
    every user running in it."""
    with _NATIVE_PROJECT_LOCK:
        return _NATIVE_PROJECT.setdefault((kind, op), RateLimiter(_native_rate(kind, op, 1)))


_PROJECT_LIMITERS: dict = {}
_PROJECT_LIMITER_LOCK = threading.Lock()


def _project_limiter(qps: float, tenant: str = "target", db=None):
    """One bucket per PROCESS **per tenant**, not per migrator.

    Every worker thread runs its own DriveMigrator with its own per-user
    limiter, which is correct for the per-user quotas and useless for the
    per-project one -- nine correctly-paced workers still present nine times
    the rate to a limit Google enforces on the project. Built once and shared
    so the fan-out cannot outrun the quota.

    Keyed by tenant, because source and target are two different GCP
    projects and Google meters each separately. One bucket made a
    permissions.list against the source compete with a permissions.create
    against the target for the same tokens, so one project's allowance was
    spent twice over while the other sat partly idle -- exactly the mistake
    _src_write_limiter and _tgt_write_limiter were split apart to fix, one
    level further out and against a far larger quota.

    `db` (the account's own ledger, when given) is where a previous run's
    discovery survives: see `starting_ceiling` below and
    `AdaptiveRateLimiter.penalise`'s permanent ceiling tightening. Advisory
    only -- a read or write that fails here must never stop a migration
    starting or running.
    """
    with _PROJECT_LIMITER_LOCK:
        if tenant not in _PROJECT_LIMITERS:
            # Adaptive, because `qps` is a guess about someone else's GCP
            # project and there is no API that will tell us the real number.
            # It starts at the configured rate and then finds the ceiling by
            # running into it: climb while clean, halve on a quota rejection.
            #
            # The floor is deliberately low enough to keep a badly
            # over-subscribed project moving and high enough that a single
            # user's work never starves.
            #
            # The ceiling is a runaway guard, NOT the intended operating
            # point. It was 200/sec, from the documented 12,000
            # queries/minute -- and that made it the binding constraint
            # again, which is the exact failure this class was written to
            # remove. Live evidence puts the real ceiling well above it:
            # presenting roughly 1,680 operations/sec still landed about
            # half of them, so this project sustains several hundred. A
            # ceiling below what the service allows is just a hardcoded rate
            # wearing a different name.
            #
            # Set high enough that AIMD is what binds. Overshoot is bounded
            # by halving on the first rejection; being stuck 5x low is not
            # bounded by anything, and reports nothing.
            guess = float(os.getenv("DRIVE_PROJECT_QPS_CEILING", "1200"))
            starting_ceiling = guess
            # A PREVIOUS run on this exact tenant may already have proven the
            # real number -- confirmed live, restarting the same migration
            # five times in one day made it re-crash into the same ~78-280/s
            # range from scratch every single time, each rediscovery costing
            # real failed items on the way down. min(), not a straight use:
            # never START above the configured safety guess, only below it.
            if db is not None:
                try:
                    learned = db.load_rate_ceiling(
                        tenant, float(os.getenv("RATE_CEILING_TTL_HOURS", "24")))
                    if learned is not None:
                        starting_ceiling = min(guess, learned)
                except Exception as exc:      # noqa: BLE001 - advisory only
                    log.warning("could not read a learned %s ceiling: %s", tenant, exc)

            # The project's limit is one number however many processes spend it:
            # a process of a pass split N ways (main._run_pass_in_processes) runs
            # at 1/N of it, and what it learns is saved as the whole project's.
            share = max(1, int(os.getenv("PROCESS_SHARE", "1") or 1))

            def _on_change(kind: str, before: float, after: float,
                          t: str = tenant, d=db, n: int = share) -> None:
                _log_rate_change(kind, before, after, t, _PROJECT_LIMITERS[t].last_reason)
                if kind == "backoff" and d is not None:
                    try:
                        d.save_rate_ceiling(t, _PROJECT_LIMITERS[t].ceiling * n)
                    except Exception as exc:      # noqa: BLE001 - advisory only
                        log.warning("could not persist the learned %s ceiling: %s", t, exc)

            _PROJECT_LIMITERS[tenant] = AdaptiveRateLimiter(
                qps / share, floor=max(4.0, qps / 8.0) / share,
                ceiling=starting_ceiling / share, on_change=_on_change)
        return _PROJECT_LIMITERS[tenant]


# A copy that waits outside its colleague's folder is given that folder's shares itself, up to this many: a folder shared
# with a whole department would cost a call a person a file (202 on one, live on a 201-user tenant), until it is placed.
STRAY_GRANTS_LIMIT = 25
# On the record of a share the new Workspace has had from somebody there, when the old side made the same one: never Bitport's to
# change or end, and once somebody there ends it, not given again.
MADE_THERE = "made in the new Workspace too"


_ROLES = ("reader", "commenter", "writer", "fileOrganizer", "organizer", "owner")


def _role_rank(role: str) -> int:
    """Drive roles from least to most access; an unknown one ranks lowest."""
    return _ROLES.index(role) if role in _ROLES else -1


# A native link check reads the whole document -- every cell of a Sheet -- and each user's
# pass runs its own pool, so users finishing Drive together read users x 7 documents at
# once. Live: 5 users (35 reads) took a 600 MB process to 3.5 GB in five minutes and the
# kernel killed it, bitport-api with it: about 70 MB a read. One cap for the process, from
# the memory there is -- a quarter of what is available, at that measured cost.
NATIVE_READ_MB = 70
_NATIVE_SLOTS: threading.Semaphore | None = None
_NATIVE_SLOTS_LOCK = threading.Lock()


def _native_slots() -> threading.Semaphore:
    global _NATIVE_SLOTS
    with _NATIVE_SLOTS_LOCK:
        if _NATIVE_SLOTS is None:
            n = int(os.getenv("NATIVE_LINK_CONCURRENCY", "0") or 0)
            if not n:
                from resources import cached_probe
                n = int(cached_probe().ram_usable_gb * 1024 * 0.25 / NATIVE_READ_MB)
            _NATIVE_SLOTS = threading.BoundedSemaphore(max(2, n))
        return _NATIVE_SLOTS


def _inherited_grants(perms: list[dict]) -> int:
    """How many of a file's grants come (at least partly) from its folder."""
    return sum(1 for x in perms
               if x.get("role") != "owner"
               and any(d.get("inherited") for d in (x.get("permissionDetails") or [])))


def limiter_stats() -> dict:
    """What each project bucket has settled on, for the dashboard.

    The rate a run converges to is the single most useful number about it --
    it says whether the migration is bounded by Google, by the box, or by a
    number somebody typed -- and until now it existed only in scrolling log
    lines nobody reads during a nine-hour run.
    """
    with _PROJECT_LIMITER_LOCK:
        return {tenant: lim.stats()
                for tenant, lim in _PROJECT_LIMITERS.items()}


def limiter_events() -> dict:
    """Each project bucket's rate changes since this was last called.

    Drains, so whoever calls it owns the events: the metrics flusher, once
    per snapshot. limiter_stats() is the settled state; this is the path it
    took to get there -- the sawtooth.
    """
    with _PROJECT_LIMITER_LOCK:
        return {tenant: [[round(t, 3), round(r, 2), k]
                         for t, r, k in lim.drain_events()]
                for tenant, lim in _PROJECT_LIMITERS.items()}


def _log_rate_change(kind: str, before: float, after: float,
                     tenant: str = "target", reason: str | None = None) -> None:
    """Say it out loud. A limiter that silently retunes itself is a limiter
    nobody can debug when a run is mysteriously slow."""
    if kind == "backoff":
        log.warning("drive %s project rate: %.1f -> %.1f/s (quota pushback: %s)",
                    tenant, before, after, reason or "unknown")
    else:
        log.info("drive %s project rate: %.1f -> %.1f/s (probing up)",
                 tenant, before, after)


# Drive refuses to grant access to an address with no Google account unless
# the request also emails them. The migration sends
# sendNotificationEmail=False on purpose -- a tenant move should not mail
# every collaborator a share notification -- so a grant to such an address
# cannot be recreated silently at all.
#
# That is a Google constraint, not a failure of this tool, and it is the
# ONLY thing 134 of one run's 422 failures turned out to be: all of them for
# a single external address on a non-Google domain. Recorded as FAILED it
# read like something to fix; it is something to decide about. But it is
# still a real loss of access on the target, so it is a named skip rather
# than a silent one.
_NO_ACCOUNT_MARKERS = ("no google account",)


def _expiry_is_settable(stamp: str) -> bool:
    """Whether Drive will accept `stamp` as an expirationTime.

    Drive takes an expiry only between now and a year out, and rejects the
    whole permissions.create if it is outside that -- so a value we cannot
    carry has to be dropped rather than allowed to fail the grant it is
    attached to. A live source permission is normally comfortably inside
    the window; this guards the boundary (a share expiring in the seconds
    it takes us to copy it) and a clock that disagrees with Google's.
    """
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    return now < when < now + timedelta(days=365)


def _is_unreachable_grantee(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(m in text for m in _NO_ACCOUNT_MARKERS)


FORM_MIME = "application/vnd.google-apps.form"


# A moved file's grant to a SOURCE account, removed once that person's target account
# holds one (DriveMigrator._drop_replaced_source_grants).
SOURCE_GRANT_REPLACED = "SOURCE_GRANT_REPLACED"


def _grant_key(p: dict) -> tuple:
    """One grant, for telling a grant a file already carries from one it needs."""
    return (*_grantee(p), p.get("role"))


def _grantee(p: dict) -> tuple:
    return p.get("type"), (p.get("emailAddress") or p.get("domain") or "").lower()


def _share_key(source_id: str, p: dict) -> str:
    """The name of a grant in the ledger."""
    return f"{source_id}:" + str({"domain": f"domain:{p.get('domain')}", "anyone": "anyone"}.get(p.get("type"), p.get("emailAddress")))


def _own_role(p: dict) -> str | None:
    """The role somebody was given on the item itself; None when all of it comes from its folder or its shared drive."""
    details = p.get("permissionDetails") or [{"role": p.get("role")}]
    return max((d.get("role") or p.get("role") for d in details if not d.get("inherited")), key=_role_rank, default=None)


def _until(p: dict) -> str:
    return (p.get("expirationTime") or "")[:16]


def _covers(there: dict | None, p: dict) -> bool:
    """Somebody has at least that role already, and for at least as long."""
    return bool(there) and _role_rank(there.get("role")) >= _role_rank(p["role"]) and (_until(there) or "9") >= (_until(p) or "9")


def _end_date_refused(exc: Exception) -> bool:
    return "expiration" in str(exc).lower()


def put_share(svc, call, file_id: str, want: dict, now: dict | None = None):
    """Give the access `want` on a file, or turn the grant `now` into it: a person has one permission on a file.
    Where Google takes no end date (403 "Expiration dates cannot be set on this item": some shared-drive files, and
    editions without them) the access goes without one, and the check goes on naming the date (acl_audit._grant_key).
    Returns Google's answer; None when only the end date was wanted, so nothing was written."""
    def write(body: dict):
        if now:
            return svc.permissions().update(
                fileId=file_id, permissionId=now["id"], body={k: body[k] for k in ("role", "expirationTime") if body.get(k)},
                removeExpiration=bool(_until(now) and not _until(want)), supportsAllDrives=True, fields="id").execute()
        return svc.permissions().create(fileId=file_id, body=body, sendNotificationEmail=False,
                                        supportsAllDrives=True, fields="id").execute()
    try:
        return call(lambda: write(want))
    except Exception as exc:
        if not want.get("expirationTime") or not _end_date_refused(exc):
            raise
        log.warning("%s: Google takes no end date for %s; shared without it", file_id, want.get("emailAddress"))
        if now and now.get("role") == want.get("role"):
            return None
        return call(lambda: write({k: v for k, v in want.items() if k != "expirationTime"}))


# expirationTime was read below and never asked for: Google sends only what a request names, so a share with an end date
# became one without (lesson 230).
PERM_FIELDS = ("nextPageToken,permissions(id,type,role,emailAddress,domain,allowFileDiscovery,permissionDetails,"
               "expirationTime,view)")


def closed_file(item: dict) -> bool:
    """A single file that opens only to whom it was shared with itself. Google has closed some on its own and lets nobody
    else do it, so its copy lies in a closed folder (DriveMigrator._closed_folder)."""
    return bool(item.get("inheritedPermissionsDisabled")) and item.get("mimeType") not in (FOLDER_MIME, SHORTCUT_MIME)


# Files at least this big go source -> target by byte range, never through scratch on disk.
STREAM_ABOVE_BYTES = 256 * 1024 ** 2


def _named(item: dict, reason: str) -> str:
    """A skip no Google API can undo, with the file's NAME on its own first line: the
    ledger keys it by id, and "recreate these by hand" needs to say which file
    (Migration detail and the header bell read it back -- api_server._uncopyable)."""
    return f"file: {item.get('name') or item.get('id')}\n{reason}"


def _in_target_domain(email: str, settings) -> bool:
    return email.rsplit("@", 1)[-1].lower() == (settings.target_domain or "").lower()


# What the TARGET directory says of an address: True (a user), False (a 404), None
# (it could not say). Process-wide -- every user of a run shares the same colleagues,
# and a run creates the accounts it needs (_ensure_target_accounts) before a pass
# starts, so nothing this caches goes stale within one.
_TARGET_ACCOUNT: dict[str, bool | None] = {}
_TARGET_ACCOUNT_LOCK = threading.Lock()


def _target_account_exists(auth, email: str) -> bool | None:
    key = email.lower()
    with _TARGET_ACCOUNT_LOCK:
        if key in _TARGET_ACCOUNT:
            return _TARGET_ACCOUNT[key]
    try:
        auth.directory("target").users().get(userKey=email, fields="primaryEmail").execute()
        found: bool | None = True
    except Exception as exc:      # noqa: BLE001 - only a 404 says "no account"
        found = False if getattr(getattr(exc, "resp", None), "status", None) == 404 else None
    with _TARGET_ACCOUNT_LOCK:
        _TARGET_ACCOUNT[key] = found
    return found


def _is_server_error(exc: Exception) -> bool:
    """Google failed, not the request: a 5xx says nothing about this grant, and retrying it is
    right. A batch reports it per grant through a callback -- never raised, so _retry never
    saw it -- and it was recorded as a permanent failure (found on a real run: one folder share
    'failed' with an HTTP 500 'Internal Error' and stayed failed until someone ran Repair)."""
    status = getattr(getattr(exc, "resp", None), "status", None)
    return status in (500, 502, 503, 504)


_QUOTA_MARKERS = (
    "quota exceeded", "ratelimitexceeded", "userratelimitexceeded",
    "rate limit exceeded", "too many requests",
)


# What a PROJECT-wide limiter may learn from. userRateLimitExceeded is one
# account's own budget, not the project's: live, a single seeduser94 403
# penalised the source project limiter (296 -> 207/s) and ratcheted its
# persisted ceiling 977 -> 281 for every later run on that tenant.
PROJECT_QUOTA_REASONS = frozenset({"rateLimitExceeded", "quotaExceeded"})


# Under this much free space on the ledger's disk, no new file is started: Google would make the
# copy and the ledger could not record it, so the next pass copies it again (a duplicate) or takes
# the failure for the route's and falls back to download-and-upload (smallbox stress, 22 Dec 2026).
LEDGER_MIN_FREE_MB = int(os.getenv("LEDGER_MIN_FREE_MB", "200"))

# The audit prefix for a copy that landed in staging but did not move out.
STRANDED_IN_STAGING = "copied to staging but move to My Drive failed"
# How long a staging drive made in the middle of a catch-up gets before the first copy into it. Made at the start of a
# pass, the first listings give it that.
STAGING_SETTLE_SEC = 3
SCRIPT_MIME = "application/vnd.google-apps.script"


def _is_project_quota_rejection(exc: Exception) -> bool:
    text = str(exc).lower()
    return (_is_quota_rejection(exc) and "userratelimitexceeded" not in text
            and "user rate limit" not in text)


def _is_quota_rejection(exc: Exception) -> bool:
    """Did Google refuse this for pacing, as opposed to for any other reason?

    Matched on the message rather than the HTTP status because 403 carries
    both "you are going too fast" and "you may not do this at all", and the
    two demand opposite responses -- slow down versus stop and report.
    """
    text = str(exc).lower()
    return any(m in text for m in _QUOTA_MARKERS)


MTIME_RECHECK_ROUNDS = 3      # late modifiedTime checks after a round that still found a re-stamp


class DriveMigrator:
    # Unlimited by default, and shared: an unlimited Budget never changes, so this is
    # safe for every instance -- including ones built without __init__ (tests do).
    # __init__ replaces it with the run's own when a sample is asked for.
    budget = Budget(None)
    gone = ""      # verification_reads.until_gone
    # Set by shared_drives.py (and the mirror): who reads the drive -- a member; the admin
    # may not be one -- and who may copy out of it. Google charges a copy's bytes to the
    # account that makes it, not to the drive it lands in and not to whoever moves it
    # afterwards (measured on the sandbox pair, 2026-10-09: a manager was refused at ~740 GB
    # of copies while accounts already refused moved 5-25 GB in every direction), so each
    # copies its own 750 GB a day, in turn. Unset: the source user reads and copies,
    # charged to `quota`, as a user's own files must be. Class-level for the same reason
    # as `budget`, and never mutated in place.
    reader: str | None = None
    copiers: tuple[str, ...] | list[str] = ()

    def __init__(self, auth, db, settings: Settings, source_user: str,
                 target_user: str, quota):
        self.budget = Budget(getattr(settings, "sample_limit", None))
        self.auth = auth
        self.db = db
        self.settings = settings
        self.source_user = source_user
        self.target_user = target_user
        self.quota = quota
        # The late modifiedTime check's list, here as well as in run(): a migrator used outside a run (the repairs'
        # comment re-syncs) had none, so _restore_modified_time recorded nothing and _verify_modified_times raised
        # AttributeError (VM re-runs, 29 Nov 2026).
        self._mtime_checks: list = []
        self._src_root: str | None = None
        self._tgt_root: str | None = None
        self._waits: dict[str, tuple] = {}      # run() reads them: _placements
        self._closed: set[str] = set()      # copies of folders with limited access, and of the folders in them
        self._closed_lock = threading.Lock()
        self._left_open = False      # Google would not close one: what this run has not brought yet waits
        # NOT captured here -- see the `src`/`tgt` properties below.
        self._src_override = None
        self._tgt_override = None
        # `limiter` stays the read/general bucket and keeps its name: it is
        # what _download_via charges once per call, and tests substitute it.
        self.limiter = RateLimiter(settings.drive_read_qps)
        self._read_limiter = self.limiter
        # Shared by every migrator in this process, because the quota it
        # models is metered per PROJECT while _read_limiter is per user.
        # Nine workers each pacing themselves correctly still issue nine
        # times the project rate; that is what produced 127,832 failed ACL
        # operations in a single run, all of them rateLimitExceeded that had
        # exhausted their retries.
        self._project_limiter = _project_limiter(settings.drive_project_qps,
                                                 "target", db=self.db)
        self._src_project_limiter = _project_limiter(
            settings.drive_project_qps, "source", db=self.db)
        # The ceiling that actually bounds a migration -- one bucket PER
        # ACCOUNT, because that is the unit Google enforces it on.
        #
        # These are two different accounts, in two different tenants, under
        # two different GCP projects: the copy is issued as the *source* user
        # and everything after it (the staging->My Drive move, the grants,
        # the modifiedTime restore) as the *target* user. A single shared
        # bucket charged both against one 3/sec allowance and left the other
        # account's identical allowance completely unspent -- roughly a third
        # of the available write budget, permanently idle.
        self._src_write_limiter = RateLimiter(settings.drive_write_qps)
        self._tgt_write_limiter = RateLimiter(settings.drive_write_qps)
        # Retained so a test (or anything else) that substitutes the old
        # single bucket still throttles both sides rather than silently
        # becoming unlimited.
        self._write_limiter = self._tgt_write_limiter
        self.delta = False
        self.stats = {"folders": 0, "files": 0, "skipped": 0, "failed": 0,
                      "acl_failed": 0}
        # `stats` is read-modify-written from every file task. With
        # drive_file_workers > 1 those tasks run concurrently inside one
        # user, and `d[k] += 1` is not atomic -- the lost update would
        # silently undercount exactly the failure counters the run is
        # judged on. Every mutation goes through _bump().
        self._stats_lock = threading.Lock()
        self._pending_shortcuts: list[tuple[dict, str]] = []
        self._staging_drive_id: str | None = None
        # Copies left in the staging drive by an earlier failed move, indexed
        # once when the drive is first resolved (see _index_staged).
        self._staged: dict[tuple, list[dict]] = {}
        self._staging_lock = threading.Lock()
        # Items whose ADOPTED staged copy also failed to move: those may cascade.
        self._adopted_move_failed: set[str] = set()
        # Copies an earlier run put in place but never recorded, indexed at the
        # first unmapped file (see _take_placed).
        self._placed: dict[tuple, list[dict]] | None = None
        self._placed_error: Exception | None = None
        self._placed_lock = threading.Lock()
        self._copies_now: dict[str, dict] | None = None      # _copies
        self._going_on: dict[tuple, bool] = {}      # _goes_on
        self._looked: dict[tuple, dict] = {}      # _seen
        self._left: set[str] = set()      # _left_with_a_colleague
        self._stays: dict[str, str] = {}      # run() reads them: this person's copies that are not the current ones any more
        self._copies_lock = threading.Lock()
        # Set up properly by _open_file_pool() at the start of run(). Defined
        # here too so a caller that drives _sync_files() directly -- several
        # tests do -- gets the serial path rather than an AttributeError.
        self._file_pool: futures.ThreadPoolExecutor | None = None
        self._file_futures: list[futures.Future] = []
        self._file_slots = threading.Semaphore(1)
        self._quota_exc: QuotaExhausted | None = None
        # Set by main.py when several source users migrate into ONE target
        # account (consolidating leavers into an archive, merging duplicate
        # accounts). Their trees would otherwise mirror into the same My
        # Drive root and interleave: two "Documents" folders, two of every
        # top-level file, and nothing on the target saying which came from
        # whom. Drive permits duplicate names, so this fails silently rather
        # than erroring. Set to a source address to nest that user's whole
        # tree under a folder of that name instead.
        self.consolidate_under: str | None = None

        # Set by shared_drives.py to point this engine at a shared drive
        # instead of the user's My Drive. Everything downstream -- the walk,
        # all three transfer modes, ACLs, comments, the modifiedTime restore
        # -- is identical, so a shared drive reuses this engine rather than
        # getting a parallel one that would need every fix applied twice.
        self.shared_drive: str | None = None
        self.target_drive_id: str | None = None
        self._copier_quota: dict[str, DailyQuotaGuard] = {}
        self._can_stage: set[str] = set()

    # -- API clients ------------------------------------------------------
    #
    # Resolved per access, never captured on the instance.
    #
    # `httplib2.Http` is not thread-safe, which is why AuthManager._service
    # caches per thread. Holding the result in `self.src` defeated that
    # completely: __init__ runs on the walk thread, so every file-pool
    # thread ended up driving that one thread's socket. It cost nothing
    # while `drive_file_workers` defaulted to 1 and nobody ran it higher;
    # the first real run at 4 died in 17 seconds with
    # `free(): invalid next size (normal)` -- glibc heap corruption, SIGABRT,
    # no Python traceback, 0 files migrated.
    #
    # The lookup is a thread-local dict hit after the first call per thread,
    # so this is not on any hot path worth optimising back into a bug.
    @property
    def src(self):
        # Read-only (auth.ReadOnlyDrive), plus files.copy into this run's own staging
        # drive once there is one. link_flip alone rewrites source sharing.
        who = self.reader or self.source_user
        svc = self._src_override or (self.auth.source_drive(who, writable=True)
                                     if self.link_flip else self.auth.source_drive(who))
        from auth import allow_copy_into
        return allow_copy_into(svc, self._staging_drive_id)

    @src.setter
    def src(self, value):
        self._src_override = value

    @property
    def tgt(self):
        return self._tgt_override or self.auth.target_drive(self.target_user)

    @tgt.setter
    def tgt(self, value):
        self._tgt_override = value

    # -- plumbing -----------------------------------------------------------
    def _retry(self, fn, label=None, write: bool = True,
               tenant: str = "target", cost: int = 1, max_retries: int | None = None,
               before_retry=None):
        """
        Every Drive call goes through here, and every call is paced.

        Three buckets, because Google meters these three things separately:

          source writes  3/sec sustained on the SOURCE account.
          target writes  3/sec sustained on the TARGET account. A different
                         account in a different tenant under a different GCP
                         project, so its allowance is entirely its own.
          reads          part of the 20,000-per-100s pool (~200/sec, per user
                         *and* per project). Effectively free at our volume.

        The write ceiling is per account and explicitly not raiseable on
        request (support.google.com/a/answer/10445916), so the only way to go
        faster is to stop leaving one of the two accounts' allowances unspent.
        Exactly one call in this engine is a source-side write -- files.copy
        -- and it used to queue behind the target's move/grant/mtime traffic
        in a single shared bucket for no reason.

        `write=True, tenant="target"` are the defaults deliberately: an
        uncategorised call is paced at the safe rate on the busier account.
        Mislabelling a write as a read, or a target write as a source one,
        is the expensive mistake (it invites 429s); the reverse only costs a
        little throughput.
        """
        # Charged on every call, read or write: the project-wide quota
        # counts all of them, so exempting writes would leave the same hole
        # in a smaller form.
        # `cost`, not 1: a BatchHttpRequest is one round trip and N
        # operations, and the project quota counts the operations. Charging
        # a 20-grant permissions batch as a single token let the true rate
        # run 20x over whatever this was configured to allow -- a limiter
        # correct by its own arithmetic and wrong against Google's.
        project = (self._src_project_limiter if tenant == "source"
                   else self._project_limiter)
        project.acquire(cost)
        if not write:
            self._read_limiter.acquire()
        elif tenant == "source":
            self._src_write_limiter.acquire()
        else:
            # Not `_tgt_write_limiter` directly: tests substitute
            # `_write_limiter`, and reading it here keeps that hook working.
            self._write_limiter.acquire()
        try:
            with until_gone(self, "drive") if tenant == "source" else contextlib.nullcontext():
                return retry_on_google_error(
                    max_retries=self.settings.max_retries if max_retries is None else max_retries,
                    base_delay=self.settings.base_backoff,
                    max_delay=self.settings.max_backoff,
                    label=label or "drive",
                    before_retry=before_retry,
                    # Learn from the FIRST rejection inside this call's own retry ladder, not
                    # only from a ladder that gave up. A single grant's ladder runs ~4 minutes
                    # deaf to its own rejections otherwise, and a concurrent sibling under the
                    # same project limiter keeps sending at the pre-rejection rate the whole
                    # time -- see resilience.retry_on_google_error's own docstring.
                    on_quota_rejection=project.penalise,
                    quota_reasons=PROJECT_QUOTA_REASONS,
                )(fn)()
        except Exception as exc:
            # The limiter cannot adapt to pushback it never hears about.
            # Only quota rejections count: a 404 or a permission error says
            # nothing about pacing, and treating them as congestion would
            # throttle a migration for reasons that have no relation to rate.
            if _is_project_quota_rejection(exc):
                project.penalise()
            raise

    def _scratch_path(self) -> str:
        os.makedirs(self.settings.scratch_dir, exist_ok=True)
        return os.path.join(self.settings.scratch_dir, uuid.uuid4().hex)

    def _download_via(self, request_factory) -> tuple[str, int]:
        """
        Drain a Drive request (get_media or export_media) to a scratch file.

        Two things here were costing more than they looked.

        The chunk size was the library default, which is 100 MB. With N
        workers the worst-case resident set is N x 100 MB of buffer for files
        that may be a few kilobytes -- on a codebase whose resources.py exists
        precisely because an 8 GB laptop swap-stalled into socket timeouts.
        An explicit size makes per-worker peak memory a known quantity, which
        is what lets resources.py derive a worker count instead of guessing
        one.

        And the limiter was acquired per *chunk*. The bucket is sized for API
        requests per second; a large file draining through it spent its tokens
        on byte transfer, throttling every other call this user had to make.
        Byte movement is bounded by bandwidth, not by the request quota, so the
        request token is taken once for the call and the chunks then run at
        whatever the link allows.
        """
        path = self._scratch_path()
        try:
            return self._drain_to(path, request_factory)
        except BaseException:
            # A download that fails partway (a refusal, a dropped link, a full disk) left its
            # partial file behind: live, 6.9 GB of them filled the box during dharan -> s.
            try:
                os.remove(path)
            except OSError:
                pass
            raise

    def _drain_to(self, path: str, request_factory) -> tuple[str, int]:
        request = request_factory()
        self.limiter.acquire()
        started = time.monotonic()
        with open(path, "wb") as fh:
            downloader = MediaIoBaseDownload(
                fh, request, chunksize=self.settings.download_chunk_bytes)
            done = False
            while not done:
                # Chunks get their own label so they do not mix with logical
                # operations. Left as-is, a download recorded one sample per
                # chunk while an upload recorded one sample for the entire
                # resumable dance inside a single .execute() -- so the read
                # side counted round trips and the write side counted
                # operations, and the two were being compared. Immaterial on a
                # corpus where 2 of 1,342 files exceed the resumable threshold;
                # badly misleading on one where they do not.
                # A download drains from the SOURCE, so its chunks belong to
                # the source project's quota. `tenant` defaults to "target",
                # which silently charged every byte of every export to the
                # wrong project's bucket.
                _, done = self._retry(lambda: downloader.next_chunk(),
                                      label="drive.get_media.chunk",
                                      write=False, tenant="source")
        # One sample for the whole download, matching how files.create is
        # measured on the other side.
        metrics.METRICS.record("drive.files.get_media",
                               time.monotonic() - started)
        return path, os.path.getsize(path)

    # -- entry point ----------------------------------------------------------
    @property
    def _protected_source(self) -> bool:
        """A real customer's (or a government's) source: never written to, and checked."""
        import domain_guard
        try:
            return domain_guard.is_protected(self.settings.source_domain or "")
        except Exception:      # noqa: BLE001 - unknown is treated as protected
            return True

    def _source_files(self) -> dict[str, dict] | None:
        """Every file this user owns on the source, by id -- or None if it could not be read."""
        try:
            d, out, token, seen = self.auth.source_drive(self.source_user), {}, None, set()
            while True:
                r = self._retry(lambda t=token: d.files().list(
                    q="'me' in owners", pageSize=1000, pageToken=t,
                    fields="nextPageToken,files(id,name,mimeType,createdTime)").execute(),
                    write=False, tenant="source")
                out.update({f["id"]: f for f in r.get("files", [])})
                token = next_page_token(r, token, seen, "Drive source tripwire inventory")
                if not token:
                    return out
        except Exception as exc:      # noqa: BLE001 - a check that cannot run says so
            log.warning("[%s] could not list the source for the change check: %s", self.source_user, exc)
            return None

    def _source_tripwire(self, before: dict[str, dict] | None) -> None:
        """A protected source must come out of a run as it went in. Its files are listed
        before this user's Drive pass and after it, and anything added or gone is recorded,
        never silent -- by the user themselves, or by this run. By id, not createdTime: a
        copy carries its original's createdTime (live, dharan.gov.np: Apps Script copies
        with the original's to the millisecond). Reads only."""
        after = self._source_files() if before is not None else None
        if after is None:
            return
        for fid, what in [(f, "created") for f in after.keys() - before.keys()] + \
                         [(f, "gone") for f in before.keys() - after.keys()]:
            f = (after if what == "created" else before)[fid]
            self.db.log_audit(self.source_user, fid, "source_change", "SOURCE_CHANGED", _named(
                f, f"{what} on the source while this user's Drive was being copied -- by the "
                   "user, or by this run; Bitport must never write there"))
            log.error("[%s] SOURCE CHANGED: %r (%s) %s on the source during the run",
                      self.source_user, f.get("name"), f.get("mimeType"), what)

    def run(self, delta: bool = False) -> dict:
        self.delta = delta
        watch = (self._protected_source and not self.shared_drive and not self.settings.dry_run)
        before = self._source_files() if watch else None
        # (item, target id, export mime) for native files that mentioned a
        # Drive id. Drained at the end of the user, when every id is known.
        self._pending_link_rewrites: list[tuple[dict, str, str]] = []
        # (item, target id) for native files copied SERVER-SIDE: repointed through
        # each app's own API at the end of the user (_rewrite_native_links).
        self._pending_native: list[tuple[dict, str]] = []
        # (target id, the modifiedTime it was restored to) -- read back at the end of the
        # user, see _verify_modified_times.
        self._mtime_checks: list[tuple[str, str]] = []
        # One query instead of one per item. get_target_id runs before every
        # create -- and again for every deferred shortcut at the end of the
        # run -- so on a resume it is the most frequent query in the engine.
        loaded = self.db.preload_mappings(self.source_user)
        if loaded:
            log.info("[%s] resuming against %d known mapping(s)",
                     self.source_user, loaded)
        if self.shared_drive:
            # A shared drive's id doubles as the id of its root folder, so it
            # substitutes directly for the My Drive root on both sides.
            src_root, tgt_root = self.shared_drive, self.target_drive_id
        else:
            src_root = self._retry(
                lambda: self.src.files().get(fileId="root", fields="id").execute(),
                write=False, tenant="source")["id"]
            tgt_root = self._retry(
                lambda: self.tgt.files().get(fileId="root", fields="id").execute(),
                write=False)["id"]
            if self.consolidate_under:
                tgt_root = self._ensure_consolidation_folder(
                    tgt_root, self.consolidate_under)

        self._src_root, self._tgt_root = src_root, tgt_root
        self._waits = {} if self.shared_drive else self._placements()
        self._stays = {} if self.shared_drive else {r["item_id"]: r["timestamp"] for r in self.db.conn.execute(
            "SELECT item_id, timestamp FROM audit_log WHERE source_user=? AND status=?", (self.source_user, HANDED_OVER))}
        # A catch-up makes its staging drive with the first file it copies (_sync_with_fallback): made at every start, it
        # came and went in both people's Drive 48 times a day with nothing to copy (lesson 216).
        if self.server_side and not self.settings.dry_run and (self.move or not delta):
            self._ensure_staging_drive()
            if self.move:
                self._resume_moves()
        try:
            self._open_file_pool()
            try:
                self._walk(src_root, tgt_root, depth=1)
                if self.settings.migrate_external_shares and not self.shared_drive:
                    if self.settings.external_shares_mode == "access":
                        self._external_access(tgt_root)
                    elif not self.delta:
                        self._walk_shared_with_me(tgt_root)
                self._drain_file_pool()
                # After the drain: a file still in flight has no ledger row yet and would be swept twice.
                if not self.shared_drive and not self.budget.limited:
                    self._sweep_owned_unreached(tgt_root)
                    self._drain_file_pool()
            finally:
                self._close_file_pool()
            self._fixup_shortcuts()
            # After the pool is drained and shortcuts are fixed: both can
            # add mappings, and a rewrite is only correct once no more are
            # coming.
            self._rewrite_pending_links()
            self._rewrite_native_links()
            self._verify_modified_times()
            if watch:
                self._source_tripwire(before)
        finally:
            # `_staging_drive_id`, not `self.server_side`.
            #
            # The fallback cascade can create a staging drive in
            # download_upload mode -- that is the whole point of it, since
            # files.copy is the only path that moves a file past its export
            # ceiling. Keying teardown on the configured MODE therefore
            # leaked a shared drive on exactly the runs that needed the
            # fallback, and left it holding copies of the operator's files.
            # Keying it on whether one was actually created cannot drift
            # from what happened.
            if self._staging_drive_id and not self.settings.dry_run:
                self._teardown_staging_drive()
        return dict(self.stats)

    @property
    def server_side(self) -> bool:
        """Every staging-drive mode takes the server-side path."""
        return self.settings.transfer_mode in STAGING_MODES

    @property
    def move(self) -> bool:
        """Move the file itself, not a copy: it leaves the source (see _sync_move)."""
        return self.settings.transfer_mode == "move"

    @property
    def link_flip(self) -> bool:
        """
        Publish each file to "anyone with the link" for the duration of the
        copy, then restore its real sharing. Opt-in; see link_transfer.py for
        why the ACL is persisted before anything is exposed.
        """
        return self.settings.transfer_mode == "link_flip"

    # -- staging shared drive (server_side mode only) --------------------------
    def _staging_drive_name(self) -> str:
        # Deterministic per user pair so an interrupted run reuses the same
        # staging drive rather than leaving a trail of orphaned ones.
        local = self.source_user.split("@")[0]
        if self.shared_drive:
            # Shared drives migrate two at a time under ONE source user, the admin. One
            # name let the first drive to finish delete the staging drive the other was
            # still copying into (empty between a move and the next copy), and every file
            # after that failed its copy and went the slow way.
            local += "-" + self.shared_drive
        return f"{self.settings.staging_drive_prefix}-{local}"

    def _ensure_consolidation_folder(self, parent_id: str, name: str) -> str:
        """The folder this source user's tree is nested under, created once.

        Looked up by name rather than kept in id_mapping on purpose: it is
        addressed by the thing that identifies it (the source address) and
        must survive a ledger that was reset, which is exactly when a re-run
        would otherwise build a second copy beside the first.
        """
        q = ("mimeType = 'application/vnd.google-apps.folder' and trashed = false "
             f"and name = '{name.replace(chr(39), chr(92) + chr(39))}' "
             f"and '{parent_id}' in parents")
        found = self._retry(lambda: self.tgt.files().list(
            q=q, pageSize=1, fields="files(id)", supportsAllDrives=True,
        ).execute(), write=False).get("files", [])
        if found:
            log.info("[%s] consolidating under existing folder %r",
                     self.source_user, name)
            return found[0]["id"]
        if self.settings.dry_run:
            log.info("[DRY RUN] would create consolidation folder %r", name)
            return parent_id
        created = self._retry(lambda: self.tgt.files().create(
            body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
            fields="id", supportsAllDrives=True).execute())
        log.info("[%s] consolidating under new folder %r", self.source_user, name)
        return created["id"]

    def _is_staging(self, drive_id: str) -> bool:
        if drive_id == self._staging_drive_id:
            return True
        try:
            name = self._retry(lambda: self.src.drives().get(driveId=drive_id, fields="name").execute(),
                               label="drive.drives.get", write=False, tenant="source").get("name") or ""
        except PermanentAPIError:      # this user holds single files of it and is not in it
            return False
        except RuntimeError:      # no answer: nobody's until the next run (lesson 309)
            return True
        return name.startswith(self.settings.staging_drive_prefix)

    def _ensure_staging_drive(self) -> None:
        """Find or create the target-org staging drive, with the source user
        as an organizer so it can copy into it.

        Once per migrator. _sync_with_fallback calls this before EVERY file's
        server-side attempt, and it had no early return: account 3's log says
        "reusing staging drive" 469,122 times -- a drives.list plus an
        organizer re-grant per file, ~940k needless calls and ~1 s of every
        file's ~2.9 s.
        """
        with self._staging_lock:
            if self._staging_drive_id:
                return
            self._ensure_staging_drive_locked()
            if self.delta:
                time.sleep(STAGING_SETTLE_SEC)

    def _ensure_staging_drive_locked(self) -> None:
        name = self._staging_drive_name()

        existing = self._retry(lambda: self.tgt.drives().list(
            q=f"name = '{name}'", pageSize=10, fields="drives(id,name)",
        ).execute(), write=False).get("drives", [])
        match = next((d for d in existing if d.get("name") == name), None)

        if match:
            self._staging_drive_id = match["id"]
            log.info("[%s] reusing staging drive %s", self.source_user,
                    self._staging_drive_id)
            self._index_staged()
        else:
            created = self._retry(lambda: self.tgt.drives().create(
                requestId=uuid.uuid4().hex, body={"name": name}, fields="id",
            ).execute())
            self._staging_drive_id = created["id"]
            log.info("[%s] created staging drive %s", self.source_user,
                    self._staging_drive_id)

        if not self.copiers:
            self._grant_staging_locked(self.source_user)

    def _grant_staging_locked(self, who: str) -> None:
        """Let `who` copy into the staging drive: whoever copies, never just the source
        user -- a shared drive's copy runs as one of its members, and granting the admin
        sent every one of those copies the slow way. Idempotent; once per account."""
        if who in self._can_stage:
            return
        try:
            self._retry(lambda: self.tgt.permissions().create(
                fileId=self._staging_drive_id,
                body={"type": "user", "role": "organizer", "emailAddress": who},
                supportsAllDrives=True, sendNotificationEmail=False, fields="id",
            ).execute())
            self._can_stage.add(who)
        except (PermanentAPIError, RuntimeError) as exc:
            log.warning("[%s] could not add %s to staging drive: %s",
                        self.source_user, who, exc)

    def _copier(self, size: int):
        """Who makes this server-side copy, and the daily allowance it is charged to.

        The first of `copiers` with room for `size` -- each its own 750 GB, Google's own
        unit -- granted onto the staging drive the first time it is picked. With none
        set, the source user, charged to `quota`. Nobody with room left raises
        QuotaExhausted, which stops the run where it can resume tomorrow.

        A file bigger than a whole day reserves the whole day, so only an account that
        has copied nothing yet today can take it, and it copies nothing after: Google
        lets an upload past the limit finish, then refuses the account the rest of the
        day."""
        cap = self.settings.effective_upload_cap()
        if not self.copiers:
            if size:
                self.quota.reserve(min(size, cap))
            return self.src, self.quota
        from auth import allow_copy_into
        for who in self.copiers:
            guard = self._copier_quota.setdefault(who, DailyQuotaGuard(self.db, who, cap))
            try:
                if size:
                    guard.reserve(min(size, cap))
            except QuotaExhausted:
                continue
            with self._staging_lock:
                self._grant_staging_locked(who)
            return allow_copy_into(self.auth.source_drive(who), self._staging_drive_id), guard
        raise QuotaExhausted(f"all {len(self.copiers)} account(s) that can copy "
                             f"{self.shared_drive or self.source_user} have spent today's "
                             f"{self.settings.daily_upload_cap_gb:g} GB")

    def _teardown_staging_drive(self) -> None:
        """Delete the staging drive, but only once it is verifiably empty --
        anything still inside is a file that was copied but never moved, and
        deleting the drive would destroy it."""
        if not self._staging_drive_id:
            return
        try:
            left = self._retry(write=False, fn=lambda: self.tgt.files().list(
                corpora="drive", driveId=self._staging_drive_id,
                includeItemsFromAllDrives=True, supportsAllDrives=True,
                pageSize=10, fields="files(id,name)",
            ).execute()).get("files", [])
        except (PermanentAPIError, RuntimeError) as exc:
            log.warning("[%s] could not inspect staging drive, leaving it in "
                       "place: %s", self.source_user, exc)
            return

        if left:
            log.warning(
                "[%s] staging drive %s still holds %d item(s) -- leaving it in "
                "place rather than deleting. These are files that were copied "
                "but not moved; re-run to finish them.",
                self.source_user, self._staging_drive_id, len(left),
            )
            return

        # files.list can report the drive empty a little before drives.delete
        # agrees -- moving an item out is processed asynchronously, so the
        # delete comes back "cannotDeleteResourceWithChildren" for a few
        # seconds afterwards. Give it a couple of tries before giving up;
        # failing here leaves harmless clutter, not lost data.
        for attempt in range(3):
            try:
                self._retry(lambda: self.tgt.drives().delete(
                    driveId=self._staging_drive_id
                ).execute())
                log.info("[%s] deleted empty staging drive", self.source_user)
                return
            except (PermanentAPIError, RuntimeError) as exc:
                if "cannotDeleteResourceWithChildren" in str(exc) and attempt < 2:
                    time.sleep(5 * (attempt + 1))
                    continue
                log.warning(
                    "[%s] staging drive %s could not be deleted (%s). It is "
                    "empty and safe to remove by hand; the next run reuses it.",
                    self.source_user, self._staging_drive_id, exc,
                )
                return

    # -- traversal ------------------------------------------------------------
    def _list_children(self, parent_id: str, owned_only: bool | None = None,
                       with_owners: bool = False, not_mine: bool = False):
        q_parts = [f"'{parent_id}' in parents", "trashed = false"]
        if not_mine:
            q_parts.append("not 'me' in owners")
        # owned_only exists to stop a file shared with four colleagues being
        # copied five times. It is meaningless inside a shared drive, where
        # every file is owned by the drive and no user is in `owners` -- and
        # applying it there matches nothing at all, silently migrating an
        # empty drive.
        apply_owned = self.settings.owned_only if owned_only is None else owned_only
        if apply_owned and not self.shared_drive:
            q_parts.append("'me' in owners")
        q = " and ".join(q_parts)
        extra = {}
        if self.shared_drive:
            extra = {"corpora": "drive", "driveId": self.shared_drive,
                     "includeItemsFromAllDrives": True}
        # owners (and driveId) only when the caller needs them -- the external-share
        # walk, which has to inspect who owns each file; the tree mirror's hot path
        # stays as it was. Both INSIDE files(...): appended after it, `owners` is an
        # invalid top-level field and Google refuses every such listing (HTTP 400
        # "Invalid field selection owners"). Until 2026-10-24 that refusal was read as
        # "a folder in another organisation's shared drive" and every item below the
        # top of a folder shared in from outside was skipped as one -- on dharan, 3,041
        # files in personal accounts' ordinary folders. Another organisation's shared
        # drive is now told by the item's own driveId.
        fields = f"nextPageToken, files({SHARED_FIELDS + ',owners,driveId' if with_owners else ITEM_FIELDS})"
        token, seen = None, set()
        while True:
            resp = self._retry(lambda t=token, fl=fields: self.src.files().list(
                q=q, pageSize=LIST_PAGE_SIZE, pageToken=t, fields=fl,
                spaces="drive", supportsAllDrives=True, **extra,
            ).execute(), label="drive.files.list", write=False,
                               tenant="source")
            token = next_page_token(resp, token, seen, "Drive child inventory")
            for f in resp.get("files", []):
                self._as_in_a_drive(f)
                if with_owners and f.get("driveId") and f.get("driveId") != self.shared_drive:
                    f["_inSharedDrive"] = True
                yield f
            if not token:
                return

    def _as_in_a_drive(self, f: dict) -> dict:
        """In a shared drive Google leaves `shared` out and says instead whether an item has access of its own, beside its
        folder's and the drive's; and a star or a folder's colour there is the reader's, not the drive's."""
        if self.shared_drive:
            f["shared"] = f.get("hasAugmentedPermissions")
            for k in PERSONAL:
                f.pop(k, None)
        return f

    def _walk_shared_with_me(self, tgt_root: str) -> None:
        """Copy files shared INTO the user from owners outside the source org.

        A file owned by a colleague is migrated by that colleague's own run,
        so copying it here too would store the same file once per recipient --
        that is what `owned_only` exists to prevent. But a file owned by an
        EXTERNAL domain has no owner inside the source org, so no other run
        will ever carry it; without this pass it is silently lost. Only those
        files are copied here.

        Everything lands at the target user's My Drive root: a shared-with-me
        file has no parent inside the user's own tree, so there is no source
        hierarchy to mirror.
        """
        # Public/link-accessible files can be visible to the user without
        # sharedWithMe=true. The coverage inventory includes these too.
        q = "not 'me' in owners and trashed = false"
        token, seen = None, set()
        while True:
            resp = self._retry(lambda t=token: self.src.files().list(
                q=q, pageSize=LIST_PAGE_SIZE, pageToken=t,
                fields=f"nextPageToken, files({SHARED_FIELDS},owners,driveId)",
                spaces="drive", supportsAllDrives=True,
            ).execute(), label="drive.files.list.sharedWithMe", write=False,
                               tenant="source")
            for f in resp.get("files", []):
                if self._owned_by_source_org(f):
                    continue
                # A server-side copy remains readable by its source caller.
                # Never feed our target copies back into this broader walk.
                target_domain = (self.settings.target_domain or "").lower()
                if any((o.get("emailAddress") or "").lower().endswith("@" + target_domain)
                       for o in f.get("owners") or []):
                    continue
                if f.get("driveId"):
                    # Another organisation's shared drive: theirs, never copied -- but recorded, as the
                    # children of a shared folder already were (81 of yipl.com.np's 129 lost shares).
                    if not self.settings.dry_run:
                        self.db.log_audit(self.source_user, f["id"], "file", "SKIPPED_OTHER_ORG_SHARED_DRIVE",
                                          f"{f.get('name')}\nin another organisation's shared drive (drive "
                                          f"{f.get('driveId')}), shared with this user -- it stays there; share it "
                                          "with the new account to keep access")
                    continue
                self._note_incoming_share(f)
                self._sync_shared_item(f, tgt_root, depth=1)
            token = next_page_token(resp, token, seen, "Drive shared-with-me inventory")
            if not token:
                return

    def _external_access(self, tgt_root: str) -> None:
        """EXTERNAL_SHARES_MODE=access (operator, 11 Dec 2026): what outsiders shared with this user reaches the new
        account without filling its storage. Runs after the user's own walk, so their own files are queued first.
        outsider_access.plan decides: grant (the source user adds the new account, same role, no email -- the one
        write auth allows after allow_grants_to), copy what cannot be granted while it fits, owe the rest. Each top-
        level item is one `outsider_access` ledger line: GRANTED / COPIED / OWED_STORAGE (or FAILED).

        A catch-up does the same with what outsiders shared since, and a copy follows its owner's edits: until lesson 281
        only a first run came here, so a partner's new file reached the new account by a check's repair or not at all."""
        import domain_guard
        import outsider_access
        import shared_drives
        fields = SHARED_FIELDS.replace("canComment)", "canComment,canShare)")
        items, token, seen = {}, None, set()
        while not shutdown_requested():
            resp = self._retry(lambda t=token: self.src.files().list(
                q="not 'me' in owners and trashed = false", pageSize=LIST_PAGE_SIZE, pageToken=t,
                fields=f"nextPageToken, files({fields},owners,driveId)", spaces="drive",
                supportsAllDrives=True, includeItemsFromAllDrives=True,
            ).execute(), label="drive.files.list.sharedWithMe", write=False, tenant="source")
            items.update({f["id"]: f for f in resp.get("files", [])})
            token = next_page_token(resp, token, seen, "Drive shared-with-me inventory")
            if not token:
                break
        self._looked.update({("source", self.source_user, i): f for i, f in items.items()})
        for f in items.values():
            self._follow_handed_over(f, tgt_root)
        org_drives = set(shared_drives.ours(self.auth, self.db, self.settings))
        org_drives |= shared_drives.undecided(self.db, {f.get("driveId") for f in items.values()} - {None})
        # Bitport's own staging drives hold copies in transit, and the source user is an organizer there: they read as
        # another org's shares (infinexcreation.com, 26 Dec 2026, incident 961, lesson 114). Another engine's too, and
        # one that a stopped run left.
        org_drives |= set(filter(self._is_staging, {f.get("driveId") for f in items.values()} - org_drives - {None}))
        top = outsider_access.tops(items, self.settings.source_domain or "", self.settings.target_domain or "",
                                   org_drives)
        here = self.db.mapped_ids(self.source_user, ("file", "folder"))      # a copy takes no more room
        sizes = outsider_access.subtree_bytes({i: {**f, "size": 0} if i in here else f for i, f in items.items()},
                                              [f["id"] for f in top])
        was = {r[0]: r[1:] for r in self.db.conn.execute(
            "SELECT item_id, status, timestamp, error_message LIKE '%exhausted % retries on %' FROM audit_log "
            "WHERE source_user=? AND item_type='outsider_access'", (self.source_user,))}
        # What was refused, or had no room, a catch-up asks for again once a day, not every half hour; what Google gave no
        # answer to, it asks at once (lesson 309).
        day_ago = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        done = {sid for sid, (status, at, unanswered) in was.items()
                if status in ("GRANTED", "COPIED", "LINK_ACCESS") or self.delta and at > day_ago and not unanswered}
        grants_allowed = not self.settings.dry_run and not domain_guard.is_government(self.settings.source_domain or "")
        room_unread = None
        try:
            q = self._retry(lambda: self.tgt.about().get(fields="storageQuota").execute(), write=False)["storageQuota"]
            free = float("inf") if not q.get("limit") else int(q["limit"]) * 0.9 - int(q.get("usage") or 0)
        except Exception as exc:      # noqa: BLE001 - unknown storage: copy nothing, owe it (never fill a pool blind)
            free, room_unread = 0, exc
        # What the user may not re-share, the new account may still open: shared by link ("anyone with the link").
        # designzgenius.com, 11 Dec 2026: sonamgears@gmail.com's 223 GB folder, view-only for creative@, opened so.
        opens, unread = set(), []
        for f in top:
            if f["id"] in done or (grants_allowed and (f.get("capabilities") or {}).get("canShare")):
                continue
            try:
                self._retry(lambda f=f: self.tgt.files().get(fileId=f["id"], fields="id",
                                                             supportsAllDrives=True).execute(), write=False)
                opens.add(f["id"])
            except PermanentAPIError:      # not open to the new account: a copy or owed
                pass
            except Exception as exc:      # noqa: BLE001 - no answer is not a no
                unread.append((f, exc))
                done.add(f["id"])
        again = []
        for f in top:
            if was.get(f["id"], ("",))[0] == "COPIED" and sizes[f["id"]] <= free:
                again.append(f)
                free -= sizes[f["id"]]
        grant, link, copy, owed = outsider_access.plan(top, sizes, grants_allowed, free, done, opens)
        log.info("[%s] outsiders' shares: %d top-level item(s): grant %d, link %d, copy %d, owe %d (%.1f GB free)",
                 self.source_user, len(top), len(grant), len(link), len(copy), len(owed),
                 (free if free != float("inf") else 0) / 1e9)
        if self.settings.dry_run:
            return

        def record(f, status, **extra):
            owner = ", ".join(o.get("emailAddress") or "" for o in f.get("owners") or []) or f"shared drive {f.get('driveId')}"
            self.db.log_audit(self.source_user, f["id"], "outsider_access", status, json.dumps(
                {"owner": owner, "name": f.get("name"), "role": outsider_access.role_of(f),
                 "folder": f.get("mimeType") == FOLDER_MIME, "link": f.get("webViewLink"),
                 "bytes": sizes.get(f["id"], 0), "grantee": self.target_user, **extra}))
        for f, exc in unread:
            record(f, "FAILED", error=f"whether the new account may open it could not be read: {exc}"[:300])
        if grant:
            from auth import allow_grants_to
            allow_grants_to(self.settings.target_domain)
        for f in grant:
            if shutdown_requested():
                return
            try:
                self._retry(lambda f=f: self.src.permissions().create(
                    fileId=f["id"], sendNotificationEmail=False, supportsAllDrives=True, fields="id",
                    body={"type": "user", "role": outsider_access.role_of(f), "emailAddress": self.target_user},
                ).execute(), label="drive.permissions.create.outsider", tenant="source")
                record(f, "GRANTED")
            except Exception as exc:      # noqa: BLE001 - the owner's org may forbid it: named, never silent
                record(f, "FAILED", error=str(exc)[:300])
        # Shortcuts go in one folder, not loose in My Drive (designzgenius: 312 at info@d.'s root, 12 Dec 2026).
        links_folder = self._links_folder(tgt_root) if link else None
        for f in link:
            if shutdown_requested():
                return
            try:
                # A shortcut in the new account's My Drive: a file opened by link is in no list of the account's.
                sc = self._retry(lambda f=f: self.tgt.files().create(body={
                    "name": f.get("name") or f["id"], "mimeType": SHORTCUT_MIME, "parents": [links_folder],
                    "shortcutDetails": {"targetId": f["id"]}}, fields="id", supportsAllDrives=True).execute())
                record(f, "LINK_ACCESS", shortcut=sc.get("id"))
            except Exception as exc:      # noqa: BLE001 - named, never silent
                record(f, "FAILED", error=str(exc)[:300])
        for f in copy:
            if shutdown_requested():
                return
            self._note_incoming_share(f)
            self._sync_shared_item(f, tgt_root, depth=1)
            record(f, "COPIED")
        for f in again:
            self._sync_shared_item(f, tgt_root, depth=1)
        for f in owed:
            if room_unread:
                record(f, "FAILED", error=f"how much room there is for it could not be read: {room_unread}"[:300])
            else:
                record(f, "OWED_STORAGE")

    LINKS_FOLDER = "Shared with you by others"

    def _links_folder(self, tgt_root: str) -> str:
        """The one folder for outsiders' shortcuts, found again by name so a re-run makes no second one."""
        q = (f"name = '{self.LINKS_FOLDER}' and '{tgt_root}' in parents and mimeType = '{FOLDER_MIME}' "
             "and trashed = false")
        hit = self._retry(lambda: self.tgt.files().list(q=q, fields="files(id)", pageSize=1).execute(),
                          write=False).get("files", [])
        if hit:
            return hit[0]["id"]
        return self._retry(lambda: self.tgt.files().create(body={
            "name": self.LINKS_FOLDER, "mimeType": FOLDER_MIME, "parents": [tgt_root]}, fields="id").execute())["id"]

    def _note_incoming_share(self, item: dict) -> None:
        """The user keeps a copy, but the LIVE file is the outsider's: Google never moves a share to
        a new account, and Bitport may not re-share someone else's file. Recorded with what the
        client's report needs to ask the owner (client_report.py) -- Bitport never mails anyone."""
        if self.settings.dry_run:
            return
        caps = item.get("capabilities") or {}
        role = "writer" if caps.get("canEdit") else "commenter" if caps.get("canComment") else "reader"
        owner = ", ".join(o.get("emailAddress") or "" for o in item.get("owners") or [])
        what = json.dumps({"owner": owner, "name": item.get("name"), "role": role,
                           "folder": item.get("mimeType") == FOLDER_MIME, "link": item.get("webViewLink")})
        self.db.log_audit(self.source_user, item["id"], "incoming_share", "SKIPPED_RESHARE_BY_OWNER", what)

    def _owned_by_source_org(self, item: dict) -> bool:
        """True if any owner of the file belongs to the source org.

        Files with a source-org owner are migrated by that owner; files whose
        owners are all from other domains are carried by nobody and need the
        external-share pass. A file with no owner information at all (or an
        unset source_domain) is treated as source-owned to stay conservative:
        guessing wrong in the other direction copies a file a colleague's run
        already owns.
        """
        source = (self.settings.source_domain or "").lower()
        owners = item.get("owners") or []
        if not source or not owners:
            return True
        for o in owners:
            email = (o.get("emailAddress") or "").lower()
            if email.endswith("@" + source):
                return True
        return False

    def _sync_shared_item(self, item: dict, tgt_parent: str, depth: int) -> None:
        """Mirror one external-owned shared item into the target root."""
        if shutdown_requested():
            # A Stop used to wait for every outsider item: 550 more were copied over 27 minutes after one
            # (designzgenius.com, 11 Dec 2026, 53,000 items shared in), and only a kill ended it.
            return
        if depth > self.settings.max_recursion_depth:
            log.warning("[%s] max_recursion_depth %d exceeded under shared item "
                        "%s — pruning", self.source_user,
                        self.settings.max_recursion_depth, item["id"])
            return
        mime = item.get("mimeType")
        if mime == FOLDER_MIME:
            tgt_id = self._sync_folder(item, tgt_parent)
            if tgt_id is not None:
                for child in self._list_children(item["id"], owned_only=False,
                                                 with_owners=True):
                    if child.get("_inSharedDrive"):
                        # Another organisation's shared drive: its content is theirs and
                        # stays with them -- recorded, so it is never silently missing.
                        self.db.log_audit(self.source_user, child["id"], "file",
                                          "SKIPPED_OTHER_ORG_SHARED_DRIVE",
                                          f"{child.get('name')}\nin another organisation's "
                                          f"shared drive (drive {child.get('driveId')}), shared with this user -- it stays "
                                          "there; share it with the new account to keep access")
                        self._bump("skipped")
                        continue
                    if self._owned_by_source_org(child):
                        continue
                    self._sync_shared_item(child, tgt_id, depth + 1)
        elif mime == SHORTCUT_MIME:
            self._defer_shortcut(item, tgt_parent)
        else:
            self._sync_file(item, tgt_parent)

    def _bump(self, key: str, n: int = 1) -> None:
        """The only writer to `stats`. See _stats_lock in __init__."""
        with self._stats_lock:
            self.stats[key] = self.stats.get(key, 0) + n
        import progress
        progress.tick(self.source_user, "drive", n)      # the heartbeat oversight's stall check reads

    def _place_later(self, source_id: str, source_parent: str, hidden: bool = False) -> None:
        """Copied to the root for now: its source folder is a colleague's, which this run cannot
        write into yet. repair.place_unreached puts it back there once that folder is copied
        (a similar tool left such files as bare shortcuts the folder's owner could not open --
        hr@yipl.com.np, Dec 2026). `hidden`: a folder its owner may not open; it gets a shortcut."""
        if not self.settings.dry_run:
            self._waits[source_id] = (source_parent, hidden)
            where = json.dumps({"parent": source_parent, **({"hidden": True} if hidden else {})})
            self.db.log_audit(self.source_user, source_id, "placement", PLACE_PENDING, where)

    def _placements(self) -> dict[str, tuple]:
        """{item: (the colleague's folder it was last noted for, whether its owner could not even open that one)}; () where an
        older record does not say, or where the copy it speaks of is no longer ours (lost in the new Workspace, to be
        migrated again)."""
        out = {}
        for sid, note, holds in self.db.conn.execute(
                "SELECT item_id, error_message, status=? OR EXISTS (SELECT 1 FROM id_mapping m WHERE m.source_user=a.source_user"
                " AND m.source_id=a.item_id) FROM audit_log a WHERE source_user=? AND item_type='placement'",
                (PLACE_PENDING, self.source_user)):
            try:
                was = json.loads(note or "{}")
                out[sid] = (was.get("parent"), bool(was.get("hidden"))) if holds else ()
            except ValueError:
                out[sid] = ()
        return out

    def _place_of_stray(self, item: dict, kind: str, tgt_root: str) -> str:
        """Where an item goes that lies in somebody else's folder: into the copy of it this user holds (an outsider's,
        shared with them), else where its own copy lies by now, a new one to the top of the Drive. It is noted for
        repair.place_unreached once for each folder it was put in: a copy they moved elsewhere since is theirs."""
        parent = (item.get("parents") or [None])[0]
        hidden = None if parent or not item.get("shared") else self._hidden_folder(self.source_user, item["id"])
        parent = parent or hidden
        copies = {r["target_id"]: r for r in (self.db.copies_of(parent, ("folder",)) if parent else ())}
        mine = next((t for t, r in copies.items() if r["source_user"] == self.source_user and not r["outdated"]), None)
        if mine and self._going_on.get((self.source_user, parent), True):      # not one whose new owner gets his own in this pass
            self._lies_in_their_own(item["id"])
            return mine
        if closed_file(item):      # in the colleague's folder, its people could open it
            self._lies_in_their_own(item["id"])
            return tgt_root
        row = self.db.conn.execute("SELECT parent_target_id FROM id_mapping WHERE source_user=? AND source_id=? AND type=?",
                                   (self.source_user, item["id"], kind)).fetchone()
        lies = (row and row[0]) or tgt_root
        if (parent not in (None, self._src_root) and (lies not in copies or copies[lies]["outdated"])
                and (self._waits.get(item["id"]) != (parent, bool(hidden)) or lies in copies)):
            self._place_later(item["id"], parent, bool(hidden))
            if hidden or self.db.conn.execute("SELECT 1 FROM id_mapping WHERE source_user=? AND target_id=? AND type='folder'",
                                              (self.source_user, lies)).fetchone():
                return tgt_root      # out of the folder of their own it was in, which may be on its way into this one
        return lies

    def _lies_in_their_own(self, source_id: str) -> None:
        """Not for a colleague's folder any more: what was noted of one goes."""
        if source_id in self._waits and not self.settings.dry_run:
            del self._waits[source_id]
            self.db.forget_grants(self.source_user, [source_id], "placement")

    def _follow_handed_over(self, f: dict, tgt_root: str) -> None:
        """What was migrated as this person's and handed to a colleague in the old Workspace since. Until lesson 295 the new
        owner's run took it for new: a second copy came to lie beside the first, which kept the content of that day. Google
        can hand a copy over too, and then may write to its new owner."""
        kind, owner = ITEM_KIND.get(f.get("mimeType"), "file"), handed_to(f, self.source_user, self.settings.source_domain)
        if not owner or kind == "shortcut" or shutdown_requested() or not self.db.get_target_id(self.source_user, f["id"], kind):
            return
        if self.db.get_target_id(owner, f["id"], kind):      # also what earlier versions brought a second time
            return self._outdated(self.source_user, f, kind, self.db.resolve_identity(owner) or owner)
        try:
            if not self._goes_on(self.source_user, f["id"]):
                return
        except QuotaExhausted:
            raise
        except Exception as exc:      # noqa: BLE001 - one item that cannot be read just now: followed at the next run
            return log.warning("[%s] %s, handed to %s, could not be read and is followed later: %s", self.source_user, f.get("name"), owner, exc)
        if (f.get("parents") or [None])[0] == self._src_root:
            self._lies_in_their_own(f["id"])
            lies = tgt_root
        else:
            lies = self._place_of_stray(f, kind, tgt_root)
        self._sync_folder(f, lies) if kind == "folder" else self._sync_files([f], lies)

    def _goes_on(self, them: str, fid: str, folder: str | None = None) -> bool:
        """Whether the copy made for `them` is the one kept up to date. Of what is still theirs it is; and of what they handed
        to a colleague, while they may edit it and the folder it lies in: their run follows it there, and the new owner may edit
        it (shares_since). Otherwise, as of what was moved into the new owner's own Drive, the new owner gets a copy of their
        own, in its place. `folder`: where it lies, if that is known. Raises where nobody can ask as them just now."""
        if (them, fid) not in self._going_on:
            self._going_on[them, fid] = self._asked_goes_on(them, fid, folder)
        return self._going_on[them, fid]

    def _asked_goes_on(self, them: str, fid: str, folder: str | None) -> bool:
        # ponytail: three reads an item, each once a run; a listing as that colleague if somebody hands over thousands
        mine = lambda i: next((r for r in self.db.copies_of(i) if r["source_user"] == them), None)      # noqa: E731
        copy, has = mine(fid), lambda who, i: any(self.db.get_target_id(who, i, k) for k in DRIVE_ITEM_TYPES)      # noqa: E731
        if not copy or copy["outdated"] or folder and has(them, folder) and not self._goes_on(them, folder):
            return False
        f = self._seen("source", them, fid)
        if f.get("ownedByMe"):
            return True
        owner, folder = handed_to(f, them, self.settings.source_domain), (f.get("parents") or [None])[0]
        if not owner or not (f.get("capabilities") or {}).get("canEdit") or has(owner, fid):
            return False
        there = self._seen("target", self.db.resolve_identity(them) or them, copy["target_id"])
        if there.get("trashed") or not there.get("ownedByMe"):
            return False
        if not folder:      # who left the team may open it no more: their copy goes on while it lies in that folder's
            folder = self._hidden_folder(them, fid)
            return any(r["target_id"] == copy["parent_target_id"] and not r["outdated"] for r in self.db.copies_of(folder or "", ("folder",)))
        lies = self._seen("source", them, folder)
        return bool(lies.get("ownedByMe") or (lies.get("capabilities") or {}).get("canEdit")
                    and (not has(them, folder) or self._goes_on(them, folder)))

    def _hidden_folder(self, them: str, fid: str) -> str | None:
        """The folder something lies in that `them`, whose it is or was, may not open. Google tells them that it lies in none;
        its people, whom the item's shares name as let in from above, are told where. Without it the item was gone from that
        folder in the new Workspace, and its people could not open it at all (lesson 299)."""
        # ponytail: two reads an item, once a run; a listing as the folder's owner if somebody has thousands
        if ("folder", them, fid) not in self._looked:
            drive, found = self.auth.source_drive(them), None
            people = every_permission(lambda t: self._retry(lambda: drive.permissions().list(
                fileId=fid, fields=PERM_FIELDS, supportsAllDrives=True, pageToken=t).execute(),
                label="drive.permissions.list", write=False, tenant="source"))
            for p in sorted(people, key=lambda p: p.get("role") != "owner"):
                who = (p.get("emailAddress") or "").lower()
                if (p.get("type") != "user" or who == them.lower() or not who.endswith("@" + (self.settings.source_domain or "?").lower())
                        or p.get("role") != "owner" and not any(d.get("inherited") for d in p.get("permissionDetails") or [])):
                    continue
                try:
                    found = (self._seen("source", who, fid).get("parents") or [None])[0]
                    if found and found == self._seen("source", who, "root").get("id"):
                        found = None      # at the top of their Drive
                except QuotaExhausted:
                    raise
                except Exception:      # noqa: BLE001 - nobody can ask as them: the next one
                    continue
                if found:
                    break
            self._looked["folder", them, fid] = {"id": found}
        return self._looked["folder", them, fid]["id"]

    def _seen(self, side: str, who: str, fid: str) -> dict:
        """An item as this person sees it, asked once a run; {} where Google says that they do not."""
        if (side, who, fid) not in self._looked:
            drive = self.auth.source_drive if side == "source" else self.auth.target_drive
            try:
                got = self._retry(lambda: drive(who).files().get(
                    fileId=fid, fields="id,parents,trashed,ownedByMe,owners(emailAddress),capabilities(canEdit)",
                    supportsAllDrives=True).execute(), write=False, tenant=side)
            except Exception as exc:      # noqa: BLE001 - only Google's own word says that they do not
                if status_of(exc) not in (403, 404):
                    raise
                got = {}
            self._looked[side, who, fid] = got
        return self._looked[side, who, fid]

    def _left_with_a_colleague(self, f: dict) -> bool:
        """Something of this person's without a copy of theirs, which was migrated as a colleague's: handed to them since. It
        stays the one copy while that colleague's run follows it (_goes_on); if not, this person gets their own, and the
        colleague's is the outdated one from then on."""
        kind = ITEM_KIND.get(f.get("mimeType"), "file")
        if self.shared_drive or not self.settings.owned_only:
            return False
        if self.db.get_target_id(self.source_user, f["id"], kind):
            if f["id"] in self._stays and not self.settings.dry_run:      # handed back: this person's is the current one again
                for r in self.db.copies_of(f["id"], (kind,)):      # and not that of who has it no more, and may not even see it
                    if r["source_user"] != self.source_user:
                        self._outdated(r["source_user"], f, kind, self.target_user)
                self.db.log_audit(self.source_user, f["id"], kind, "SUCCESS", at=self._stays.pop(f["id"]))
            return False
        import shared_drives
        for row in self.db.copies_of(f["id"], (kind,)) if kind != "shortcut" else ():      # one is made anew: _bin_the_first
            them = row["source_user"]
            if row["outdated"] or shared_drives.Inside(self.auth, self.db, self.settings, them).drive_of(f["id"]):
                continue
            was = self.db.get_audit(self.source_user, f["id"], kind)
            known = bool(was) and was["status"] == WITH_A_COLLEAGUE
            try:
                stays = (self.settings.migrate_external_shares and self.settings.external_shares_mode == "access"
                         and self.db.conn.execute("SELECT 1 FROM identity_map WHERE source_email=? AND entity_type='user'",
                                                  (them,)).fetchone()      # not of somebody who has left
                         and self._goes_on(them, f["id"], (f.get("parents") or [None])[0]))
            except QuotaExhausted:
                raise
            except Exception as exc:      # noqa: BLE001 - their sign-in has ended, say: it stays as it was decided before
                log.info("[%s] %s, handed over by %s: nobody can ask as them (%s)", self.source_user, f.get("name"), them, exc)
                stays = known
            if stays:
                self._left.add(f["id"])
                if not known and not self.settings.dry_run:
                    self.db.log_audit(self.source_user, f["id"], kind, WITH_A_COLLEAGUE, _named(
                        f, f"handed over in the old Workspace after it was migrated: the copy of {self.db.resolve_identity(them)} "
                           f"goes on, and {self.target_user} may edit it"))
                return True
            self._outdated(them, f, kind, self.target_user)
        return False

    def _outdated(self, them: str, f: dict, kind: str, now: str) -> None:
        """The record keeps its time: what somebody edited in the copy since stays known as theirs (account_in_use.last_write)."""
        was = self.db.get_audit(them, f["id"], kind)
        if not self.settings.dry_run and not (was and was["status"] == HANDED_OVER):
            self.db.log_audit(them, f["id"], kind, HANDED_OVER, _named(
                f, f"handed over in the old Workspace after it was migrated: {now} has the current copy, and this one stays as it "
                   "was that day"), at=was and was["timestamp"])

    def _own_items(self, only: str, what: str):
        """Every item this user owns, a page at a time."""
        token, seen = None, set()
        while not shutdown_requested():
            r = self._retry(lambda t=token: self.src.files().list(
                q=f"'me' in owners and trashed = false and {only}", pageSize=1000, pageToken=t,
                fields=f"nextPageToken,files({ITEM_FIELDS})").execute(), write=False, tenant="source")
            yield r.get("files", [])
            token = next_page_token(r, token, seen, what)
            if not token:
                return

    def _sweep_owned_unreached(self, tgt_root: str) -> None:
        """What the user owns that no walk from their root reaches, in a full run and in every catch-up: an orphan with no
        parent (Forms leaves its responses Sheet so), and what lies in somebody else's folder. dharan.gov.np, 23 Nov
        2026: neither was ever attempted. Swept in the first run only, an edit, a new file or a new name in a colleague's
        folder stayed in the old Workspace, and shortcuts were never asked for (lesson 254).

        The top-most folders first, each walked with what is in it: one by one, their files lost the tree (designzgenius.com,
        11 Dec 2026). A folder in the user's own tree was walked, or pruned at the depth limit, and stays so."""
        folders = [f for page in self._own_items(f"mimeType = '{FOLDER_MIME}'", "Drive unreached-folder inventory")
                   for f in page if f.get("mimeType") == FOLDER_MIME]
        folders = [f for f in folders if not self._left_with_a_colleague(f)]      # what lies in one is a stray
        own = {self._src_root, *(f["id"] for f in folders)}
        stray = lambda f: (f.get("parents") or [None])[0] not in own      # noqa: E731
        for f in filter(stray, folders):
            if shutdown_requested():
                return
            tgt = self._sync_folder(f, self._place_of_stray(f, "folder", tgt_root))
            if tgt is not None:
                self._walk(f["id"], tgt, 1)
        self._drain_file_pool()      # the orphan folders' files are in flight: unmapped yet, they would be swept twice
        by_parent: dict[str, list] = {}
        for page in self._own_items(f"mimeType != '{FOLDER_MIME}'", "Drive unreached-file inventory"):
            for f in page:
                if self._left_with_a_colleague(f):
                    continue
                if f.get("mimeType") == SHORTCUT_MIME:
                    if stray(f):
                        self._defer_shortcut(f, self._place_of_stray(f, "shortcut", tgt_root))
                # And what the first run never attempted: a file the walk copied, failed or decided to skip has a record.
                elif f.get("mimeType") != FOLDER_MIME and (stray(f) or not self.delta and not self._left_open
                        and not self.db.get_target_id(self.source_user, f["id"], "file") and not self.db.conn.execute(
                            "SELECT 1 FROM audit_log WHERE source_user=? AND item_id=? LIMIT 1", (self.source_user, f["id"])).fetchone()):
                    by_parent.setdefault(self._place_of_stray(f, "file", tgt_root), []).append(f)
        for tgt, items in by_parent.items():
            if new := sum(not self.db.get_target_id(self.source_user, f["id"], "file") for f in items):
                log.info("[%s] %d owned file(s) no walk reached, copied into %s", self.source_user, new, tgt)
                self.stats["unreached_swept"] = self.stats.get("unreached_swept", 0) + new
            self._sync_files(items, tgt)
        if not shutdown_requested() and not self.settings.dry_run:      # handed back, or binned
            for fid, kind in self.db.conn.execute("SELECT item_id, item_type FROM audit_log WHERE source_user=? AND status=?",
                                                  (self.source_user, WITH_A_COLLEAGUE)).fetchall():
                if fid not in self._left:
                    self.db.forget_grants(self.source_user, [fid], kind)

    def _walk(self, src_parent: str, tgt_parent: str, depth: int) -> None:
        if depth > self.settings.max_recursion_depth:
            log.warning("[%s] max_recursion_depth %d exceeded under %s — pruning",
                       self.source_user, self.settings.max_recursion_depth, src_parent)
            return
        # Files in this folder are collected and handled as one stage rather
        # than inline, so they can run concurrently (see _sync_files). Folders
        # stay strictly serial and depth-first: a child's copy needs its
        # parent's target id, so parallelising the tree would race the very
        # ordering the mirror depends on.
        files: list[dict] = []
        for item in self._list_children(src_parent):
            # migrate_user() only checks SHUTDOWN between whole services, so
            # a large tree would otherwise be walked to the end regardless
            # of how long ago Stop was pressed. An item not yet reached is
            # simply not in the ledger, same as any other not-yet-run one --
            # same reasoning as the QuotaExhausted check in _sync_files
            # below, which this mirrors.
            if shutdown_requested():
                break
            # A sample has seen enough: stop here rather than walk on and create
            # folders nothing will be put in.
            if self.budget.exhausted:
                break
            self._lies_in_their_own(item["id"])
            if self._left_with_a_colleague(item):
                continue
            mime = item.get("mimeType")
            if mime == FOLDER_MIME:
                tgt_id = self._sync_folder(item, tgt_parent)
                if tgt_id is not None:
                    self._walk(item["id"], tgt_id, depth + 1)
            elif mime == SHORTCUT_MIME:
                self._defer_shortcut(item, tgt_parent)
            else:
                # Spent when a file is FOUND, not when it is synced (which is after
                # this loop): otherwise every folder is walked into and created
                # before the budget has noticed anything was taken.
                # A sample takes SMALL files only, so each can be compared byte for byte.
                if self.budget.limited and int(item.get("size") or 0) > self.settings.sample_max_file_bytes:
                    continue
                if not self.budget.take():
                    break
                files.append(item)
        self._sync_files(files, tgt_parent)
        self._sync_outsiders_here(src_parent, tgt_parent, depth)

    def _sync_outsiders_here(self, src_parent: str, tgt_parent: str, depth: int) -> None:
        """Copy what someone outside the source org put into this user's own folder.

        The walk lists `'me' in owners`, and the shared-with-me pass sees only what was
        shared with the user directly -- a file a personal account uploaded into a folder
        the user shared with it is in neither (live, dharan: ward15tax@gmail.com's files in
        ward15's folders, ~77 across 6 users, never in the ledger). Nobody else's run can
        carry it, so it is copied here, in place. A colleague's file stays with the
        colleague's run; one the target domain owns is already Bitport's own copy.
        """
        if (shutdown_requested() or self.shared_drive or not self.settings.migrate_external_shares
                or not self.settings.owned_only):
            return
        target = (self.settings.target_domain or "").lower()
        for child in self._list_children(src_parent, owned_only=False, with_owners=True, not_mine=True):
            if child.get("_inSharedDrive") or self._owned_by_source_org(child):
                continue
            if target and all((o.get("emailAddress") or "").lower().endswith("@" + target)
                              for o in child.get("owners") or []):
                continue
            self._sync_shared_item(child, tgt_parent, depth)

    # -- the file pool ---------------------------------------------------------
    #
    # One pool for the whole user, not one per folder.
    #
    # Why per file concurrency at all. The server-side path issues ~5.7 API
    # calls per file (copy, permissions.list, the batched grant create, the
    # staging move, the modifiedTime restore) and each blocks on its own round
    # trip. Measured on the live tenant: 5.25 req/s aggregate across 8 user
    # workers is 0.66 req/s *per user*, against a per-account ceiling of 3
    # sustained writes/sec -- a user thread spends most of its life waiting,
    # at roughly a fifth of the rate Google would allow it. Adding user
    # workers cannot fix that: the batch cannot finish before its slowest
    # single user, and that user is one thread.
    #
    # Why the pool spans the run rather than a folder. A per-folder pool
    # rebuilt itself and then blocked until that folder drained, so the walk
    # alternated between N-wide bursts and a strictly serial stretch of
    # folder creates -- and a folder holding fewer files than there are
    # workers could never fill them. Submitting into one long-lived pool as
    # files are discovered keeps it fed across folder boundaries, which is
    # what actually holds utilisation near the ceiling.
    #
    # The ceiling is still respected. Every call goes through the per-account
    # token buckets in _retry(), so N workers interleave into the same
    # per-account rate rather than multiplying it. This raises utilisation of
    # a ceiling we are far below; it cannot exceed it.
    def _open_file_pool(self) -> None:
        workers = max(1, int(getattr(self.settings, "drive_file_workers", 1)))
        self._quota_exc: QuotaExhausted | None = None
        self._file_futures: list[futures.Future] = []
        self._file_pool: futures.ThreadPoolExecutor | None = None
        if workers <= 1:
            return
        self._file_pool = futures.ThreadPoolExecutor(
            max_workers=workers,
            thread_name_prefix=f"drive-{self.source_user.split('@')[0]}",
        )
        # Backpressure. Without it the walk runs ahead of the copies and the
        # queue grows to the size of the whole corpus -- fine at 8k files,
        # not at 500k. A few batches of slack is enough to keep the pool from
        # ever going idle between folders.
        self._file_slots = threading.Semaphore(workers * 8)

    def _wait_for_ledger_room(self) -> None:
        """Pause, not fail, while the ledger's disk is nearly full; go on once there is room or
        on Stop. Logged once with "disk is full", which opens the disk_full incident."""
        path = os.path.dirname(os.path.abspath(self.settings.db_path or ".")) or "."
        warned = False
        while (shutil.disk_usage(path).free < LEDGER_MIN_FREE_MB << 20
               and not shutdown_requested()):
            if not warned:
                log.warning("[%s] the ledger's disk is full (under %d MB free on %s): pausing until "
                            "there is room", self.source_user, LEDGER_MIN_FREE_MB, path)
                warned = True
            time.sleep(5)
        if warned:
            log.warning("[%s] the ledger's disk has room again: going on", self.source_user)

    def _run_file_task(self, item: dict, tgt_parent: str) -> None:
        try:
            # Queued before Stop, run after it: skipped, so not in the ledger and
            # picked up by the next run. Live, 453 files copied after the signal.
            if shutdown_requested():
                return
            self._sync_file(item, tgt_parent)
        except QuotaExhausted as exc:
            # The 750 GB/day cap is spent. Record it so the walk stops
            # submitting; continuing would just log failures against a wall.
            self._quota_exc = exc
        except Exception as exc:  # noqa: BLE001 - one file must not kill the run
            log.exception("[%s] file task crashed: %s", self.source_user, exc)
            self._bump("failed")
        finally:
            self._file_slots.release()

    def _sync_files(self, files: list[dict], tgt_parent: str) -> None:
        """Hand one folder's files to the pool, or copy them inline at 1.

        Not after Stop: _walk breaks out of every folder on the stack, and each
        one then handed over the files it had already collected."""
        if self._file_pool is None:
            for item in files:
                self._wait_for_ledger_room()
                if shutdown_requested():
                    return
                self._sync_file(item, tgt_parent)
            return
        for item in files:
            self._wait_for_ledger_room()
            if shutdown_requested():
                return
            if self._quota_exc is not None:
                raise self._quota_exc
            self._file_slots.acquire()
            self._file_futures.append(
                self._file_pool.submit(self._run_file_task, item, tgt_parent))
        # Futures accumulate for the length of the run otherwise, purely to be
        # counted at the end. The tasks already record their own outcomes.
        if len(self._file_futures) > 4096:
            self._file_futures = [f for f in self._file_futures if not f.done()]

    def _drain_file_pool(self) -> None:
        """Block until every submitted file has finished.

        Must complete before _fixup_shortcuts(): a shortcut is resolved
        against the target id of the file it points at, so resolving one
        while its target is still mid-copy would find no mapping and drop
        the link.
        """
        if self._file_pool is None:
            return
        futures.wait(self._file_futures)
        self._file_futures = []
        if self._quota_exc is not None:
            raise self._quota_exc

    def _close_file_pool(self) -> None:
        if self._file_pool is not None:
            self._file_pool.shutdown(wait=True)
            self._file_pool = None

    # -- folders ---------------------------------------------------------------
    def _sync_folder(self, item: dict, tgt_parent: str) -> str | None:
        item = {**item, "_bitport_source_user": self.source_user}
        _CURRENT_ITEM.set((self, item))
        existing = self.db.get_target_id(self.source_user, item["id"], "folder")
        limited = bool(item.get("inheritedPermissionsDisabled"))
        if existing:
            if limited or tgt_parent in self._closed:
                self._closed.add(existing)
            now = self._copies().get(existing) if (self.delta or limited) and not self.settings.dry_run else None
            if now is not None and not self._limit(item, existing, bool(now.get("limited"))):
                return None
            if self.db.acl_pending(self.source_user, item["id"]) and not self.settings.dry_run:
                self._finish_item(item, existing, comments=False, resume=True)
            if self.delta:
                self._catch_up(item, existing, tgt_parent, "folder")
            return existing

        if (item.get("capabilities") or {}).get("canListChildren") is False:
            self.db.log_audit(self.source_user, item["id"], "folder", "SKIPPED_LIMITED", _named(
                item, "only chosen people may open it, and this person is not one of them" if not self.shared_drive else
                "in a shared drive: only chosen people may open it, and nobody Bitport can work as is one of them"))
            self._bump("skipped")
            return None

        if self.settings.dry_run:
            log.info("[DRY RUN] would create folder %s", item["name"])
            self._bump("folders")
            return f"dryrun:{item['id']}"

        tgt_parent = self._parent_in_use(tgt_parent)
        # The folder an earlier run made here, its mapping since lost, is adopted, so the files
        # under it find their own copies instead of a new, empty folder beside it.
        placed = self._take_placed(item, tgt_parent)
        if placed is None:
            body = {"name": item["name"], "mimeType": FOLDER_MIME, "parents": [tgt_parent]}
            if item.get("modifiedTime"):
                body["modifiedTime"] = item["modifiedTime"]
            if item.get("createdTime"):
                body["createdTime"] = item["createdTime"]
            body.update(carried_metadata(item))
            try:
                tgt_id = failpoints.hit("drive.folder.created", {"id": self._make_folder(body, limited)},
                                        user=self.source_user)["id"]
            except (PermanentAPIError, RuntimeError) as exc:
                self.db.log_audit(self.source_user, item["id"], "folder", "FAILED", str(exc))
                self._bump("failed")
                return None
            if limited:
                self.db.setting_carried(self.source_user, f"limited:{tgt_id}", True)
        else:
            tgt_id = placed["id"]
            if not self._limit(item, tgt_id):
                return None

        if limited or tgt_parent in self._closed:
            self._closed.add(tgt_id)
        self.db.record_mapping(self.source_user, item["id"], tgt_id, "folder",
                               parent_target_id=tgt_parent, source_name=item["name"])
        self.db.log_audit(self.source_user, item["id"], "folder", "SUCCESS",
                          modified_time=item.get("modifiedTime"))
        self._bump("folders")
        self._finish_item(item, tgt_id, comments=False, resume=placed is not None, force_mtime_restore=limited)
        return tgt_id

    def _make_folder(self, body: dict, closed: bool) -> str:
        """A new folder on the target. One to be closed is closed before anybody and anything can go in (Google takes that
        as an update only), and taken away again when Google would not."""
        made = with_carried_fallback(lambda b: self._retry(lambda: self.tgt.files().create(
            body=b, fields="id", supportsAllDrives=True).execute()), body)["id"]
        if closed:
            try:
                self._close(made)
            except (PermanentAPIError, RuntimeError):
                with contextlib.suppress(PermanentAPIError, RuntimeError):
                    self._retry(lambda: self.tgt.files().delete(fileId=made, supportsAllDrives=True).execute())
                raise
        return made

    def _close(self, target_id: str, closed: bool = True) -> None:
        self._retry(lambda: self.tgt.files().update(
            fileId=target_id, body={"inheritedPermissionsDisabled": closed}, fields="id",
            supportsAllDrives=True).execute(), label="drive.files.limit")

    def _limit(self, item: dict, target_id: str, closed: bool = False) -> bool:
        """A folder with limited access opens only to whom it was shared with itself, and its copy follows it in that
        (lesson 256). One that somebody in the new Workspace opened again, or closed, stays so. `closed`: as the copy is
        now. False when Google would not: then nothing more is put in it."""
        want, key = bool(item.get("inheritedPermissionsDisabled")), f"limited:{target_id}"
        seen = self.db.mirror_fingerprint(self.source_user, f"setting:{key}") is not None      # closed in the old one before this run
        ours = seen and not self.db.setting_due(self.source_user, key, True)      # and Bitport closed the copy, nobody else
        if want != closed and not (seen and keeps(self.settings) if want else not ours):
            try:
                self._close(target_id, want)
            except (PermanentAPIError, RuntimeError) as exc:
                self.db.log_audit(self.source_user, item["id"], "folder", "FAILED", f"limited access could not be set: {exc}")
                self._bump("failed")
                self._left_open = self._left_open or want
                return False
            self._restore_modified_time(target_id, item, 1)
            self.db.log_audit(self.source_user, item["id"], "folder", "SUCCESS", modified_time=item.get("modifiedTime"))
            if want:
                self.db.setting_carried(self.source_user, key, True)
        elif want and not seen:
            self.db.setting_carried(self.source_user, key, not keeps(self.settings) or "by somebody there")
        if not want and seen:
            self.db.setting_forgotten(self.source_user, key)      # closed again one day, it is to be closed here again
        return True

    def _closed_folder(self, tgt_parent: str) -> str:
        """Where the copy of a single file with limited access goes. Google has closed some files itself and takes the order
        from nobody else, so its copy lies in a closed folder inside the one it belongs in. The top of a My Drive lets
        nobody in."""
        if self.settings.dry_run:
            return tgt_parent
        place = self._parent_in_use(tgt_parent)
        if place == self._tgt_root and not self.shared_drive or place not in (tgt_parent, self._tgt_root):
            return place      # a closed folder already, where theirs is in the bin
        tgt_parent = place
        with self._closed_lock:
            made = self.db.get_target_id(self.source_user, tgt_parent, "limited_folder")
            if not made or self._gone(made):
                made = self._make_folder({"name": "Limited access", "mimeType": FOLDER_MIME, "parents": [tgt_parent]}, True)
                self.db.record_mapping(self.source_user, tgt_parent, made, "limited_folder", parent_target_id=tgt_parent)
            return made

    # -- files -------------------------------------------------------------------
    def _sync_file(self, item: dict, tgt_parent: str) -> None:
        item = {**item, "_bitport_source_user": self.source_user}
        is_native = str(item.get("mimeType", "")).startswith("application/vnd.google-apps.")
        existing = self.db.get_target_id(self.source_user, item["id"], "file")
        if closed_file(item) and (not existing or self.delta and (not keeps(self.settings) or existing in self._copies())):
            try:
                tgt_parent = self._closed_folder(tgt_parent)
            except (PermanentAPIError, RuntimeError) as exc:
                self.db.log_audit(self.source_user, item["id"], "file", "FAILED", f"no closed folder for it: {exc}")
                self._bump("failed")
                return
        if existing:
            if (self.settings.rewrite_drive_links and item.get("mimeType") in _NATIVE_KIND
                    and not self.settings.dry_run
                    and (self.settings.redo_unrewritten_links
                         or self.db.links_pending(self.source_user, item["id"])
                         or self._links_failed(item["id"]))):
                # A redo also repoints natives copied before the in-place rewrite
                # existed; one already clean produces no request at all. Without a redo,
                # a copy a stopped run left due its rewrite gets it now.
                self._pending_native.append((item, existing))
            if self.db.acl_pending(self.source_user, item["id"]) and not self.settings.dry_run:
                self._finish_item(item, existing, resume=True)
            if self.delta:
                self._catch_up(item, existing, tgt_parent, "file")
            else:
                self._bump("skipped")
            return

        if not item.get("capabilities", {}).get("canDownload", True):
            status, why = no_copy(item.get("mimeType") or "")
            self.db.log_audit(self.source_user, item["id"], "file", status, _named(item, why))
            self._bump("skipped")
            return

        if self.settings.dry_run:
            log.info("[DRY RUN] would copy file %s", item["name"])
            self._bump("files")
            return

        tgt_parent = self._parent_in_use(tgt_parent)
        placed = self._take_placed(item, tgt_parent)
        if placed:
            self._landed(item, placed["id"], tgt_parent, placed,
                         note="adopted: an earlier run copied it and stopped before recording it")
            return
        self._sync_with_fallback(item, tgt_parent, is_native)

    @staticmethod
    def _placed_key(f: dict, parent: str) -> tuple:
        # createdTime is carried from the source by every copy path and never moves
        # after, so with the folder, the name and the type it names Bitport's own copy.
        return (parent, f.get("name"), f.get("mimeType"), (f.get("createdTime") or "")[:19])

    target_preexisting = 0           # files/folders the target held before this user's first migrated item

    def _take_placed(self, item: dict, tgt_parent: str) -> dict | None:
        """A copy an earlier run put in its folder and was stopped before recording:
        _landed writes the mapping first, so a kill between the copy landing and that
        write left it unmapped -- and with no sharing, comments or time restore yet.
        The next run copied the file again and the first copy stayed beside it (33 on
        account 3's one-to-one check). Claimed here so no other worker takes it, and
        finished by _landed exactly as if it had just landed. Not in move mode: a moved
        file keeps its own id and cannot be left behind like this."""
        if self.move or not item.get("createdTime"):
            return None
        key = self._placed_key(item, tgt_parent)
        with self._placed_lock:
            if self._placed_error is not None:
                raise RuntimeError(f"Drive target inventory remains unavailable: {self._placed_error}") \
                    from self._placed_error
            if self._placed is None:
                try:
                    self._placed = self._index_placed()
                except Exception as exc:
                    # One failed mailbox-wide inventory must not trigger one
                    # full target listing per file worker.
                    self._placed_error = exc
                    raise
            candidates = self._placed.get(key) or []
            for i, f in enumerate(candidates):
                if item.get("md5Checksum") and f.get("md5Checksum") != item["md5Checksum"]:
                    continue
                log.info("[%s] adopting the copy of %s an earlier run left unrecorded "
                         "instead of copying again", self.source_user, item.get("name"))
                return candidates.pop(i)
        return None

    def _index_placed(self) -> dict[tuple, list[dict]]:
        """The target's files AND folders no mapping names, by _placed_key. One listing per user.
        Folders too: a user whose mappings were lost (an A/B arm cleared it.department@'s, account 3)
        would otherwise get every folder re-created and every file copied again beside its first copy."""
        mapped = set(self.db.mapped_ids(self.source_user, ("file", "folder")).values())
        where = self._where_copies()
        out: dict[tuple, list[dict]] = {}
        token, seen = None, set()
        while True:
            resp = self._retry(lambda t=token: self.tgt.files().list(
                pageSize=1000, pageToken=t, **where,
                fields="nextPageToken,files(id,name,mimeType,createdTime,modifiedTime,"
                       "md5Checksum,parents)").execute(), write=False)
            token = next_page_token(resp, token, seen, "Drive target inventory")
            for f in resp.get("files", []):
                if f["id"] not in mapped:
                    for p in f.get("parents") or []:
                        out.setdefault(self._placed_key(f, p), []).append(f)
            if not token:
                self.target_preexisting = sum(len(v) for v in out.values())
                if self.target_preexisting and not mapped:
                    log.warning("[%s] the target already holds %d file(s)/folder(s) before any was migrated "
                                "(none is in the ledger): a copy matching a source file's folder, name, type and "
                                "created time is adopted, the rest stays beside the migrated files",
                                self.source_user, self.target_preexisting)
                return out

    # -- strategy cascade ------------------------------------------------------
    # The Google types a server-side copy lands where it is asked to. Live, dharan.gov.np:
    # Forms ("Copy of <name>") and Apps Script projects (same name, same createdTime)
    # copied into the run's staging drive ALSO left copies in the source user's own My
    # Drive, and each later pass copied those again.
    _COPIES_IN_PLACE = {"application/vnd.google-apps.document", "application/vnd.google-apps.spreadsheet",
                        "application/vnd.google-apps.presentation", "application/vnd.google-apps.drawing"}

    def _form_sheets(self) -> set | None:
        """Ids of the Sheets that collect a Form's responses, for every Form this user can
        see -- or None when any of them could not be read (then no Sheet is known safe).
        Read-only. Google's audit log on dharan.gov.np: copying a Form's responses Sheet
        to another organisation made Google copy the Form too, as "Copy of <form>" in the
        source owner's My Drive (copy_type internal, no app) -- nothing Bitport asked for."""
        if getattr(self, "_form_sheets_cache", False) is not False:
            return self._form_sheets_cache
        found: set | None = set()
        try:
            d, token, seen = self.src, None, set()
            while True:
                r = self._retry(lambda t=token: d.files().list(
                    q=f"mimeType='{FORM_MIME}' and trashed=false", pageSize=1000, pageToken=t,
                    fields="nextPageToken,files(id)").execute(), write=False, tenant="source")
                for f in r.get("files", []):
                    got = self._retry(lambda fid=f["id"]: self.auth.api(
                        "source", "forms", self.reader or self.source_user).forms().get(
                        formId=fid, fields="linkedSheetId").execute(), label="forms.get")
                    if got.get("linkedSheetId"):
                        found.add(got["linkedSheetId"])
                token = next_page_token(r, token, seen, "Drive Form Sheet inventory")
                if not token:
                    break
        except Exception as exc:      # noqa: BLE001 - unknown: no Sheet is known safe
            log.info("[%s] could not read which Sheets collect Form responses (%s); "
                     "no Sheet is copied server-side", self.source_user, exc)
            found = None
        self._form_sheets_cache = found
        return found

    def _image_free(self, item: dict) -> bool:
        """Whether a Doc holds no image (one read, its inline objects only). Rendered on a. -> b. (22 Nov 2026): the
        .docx round trip re-lays every text Doc's lines (16 of 16 differ, 10k-125k px) while RTF renders them
        pixel-identical; with an image .docx is the one that matches (RTF 1,202 px). Unknown keeps .docx."""
        try:
            doc = self._retry(lambda: self.auth.api("source", "docs", self.reader or self.source_user).documents().get(
                documentId=item["id"], includeTabsContent=True,
                fields="tabs(documentTab(inlineObjects,positionedObjects))").execute(), label="docs.images")
        except Exception:      # noqa: BLE001 - .docx, the long-standing route
            return False
        return not any((t.get("documentTab") or {}).get("inlineObjects") or (t.get("documentTab") or {}).get("positionedObjects")
                       for t in doc.get("tabs") or [])

    def _discard_rebuild(self, item: dict, mime: str, started: str) -> None:
        """A rebuild creates the file at the user's root, then fills it; when the fill fails the empty file stayed,
        unmapped, one more each run (c01's "Oversized Doc": a Docs 503 on every run, six copies by run 7). Deleted:
        only this name and type, at the root, created since the rebuild began, and mapped by nothing."""
        name = item["name"].replace("\\", "\\\\").replace("'", "\\'")
        try:
            found = self._retry(lambda: self.tgt.files().list(
                q=f"name = '{name}' and mimeType = '{mime}' and 'root' in parents and trashed = false "
                  f"and createdTime >= '{started}'", fields="files(id)", pageSize=10).execute()).get("files", [])
            for f in found:
                if not self.db.conn.execute("SELECT 1 FROM id_mapping WHERE target_id=?", (f["id"],)).fetchone():
                    self._retry(lambda fid=f["id"]: self.tgt.files().delete(fileId=fid).execute())
                    log.info("[%s] removed the half-made rebuild of %s", self.source_user, item.get("name"))
        except Exception as exc:      # noqa: BLE001 - the item's own failure is what matters; say this one too
            log.warning("[%s] could not remove a half-made rebuild of %s: %s", self.source_user, item.get("name"), exc)

    def _strategies_for(self, item: dict, is_native: bool) -> list:
        strategies = self._file_strategies(is_native)
        mime = item.get("mimeType") or ""
        if (self._protected_source and mime == "application/vnd.google-apps.spreadsheet"
                and any(n == "server_side" for n, _ in strategies)):
            sheets = self._form_sheets()
            if sheets is None or item.get("id") in sheets:
                strategies = [s for s in strategies if s[0] != "server_side"]
        if (self._protected_source and mime.startswith("application/vnd.google-apps.")
                and mime not in self._COPIES_IN_PLACE):
            # A protected source is never written to: any other Google type goes another
            # way, or is listed for a person, rather than risk a copy beside the original.
            strategies = [s for s in strategies if s[0] != "server_side"]
        if mime == SCRIPT_MIME:
            # Drive copies a script into the staging drive, then refuses to move it to another
            # organisation's My Drive (403 insufficientFilePermissions; a. -> b., 18 Nov 2026), and the
            # copy is left stranded with no fallback. A script goes by download and upload only.
            strategies = [s for s in strategies if s[0] != "server_side"]
        from transfer_policy import choose
        decision = choose(self.settings, item, [name for name, _ in strategies])
        if decision["adaptive"]:
            self.db.log_audit(self.source_user, item["id"], "transfer_route", "SELECTED", json.dumps(decision))
            methods = dict(strategies)
            strategies = [(name, methods[name]) for name in decision["order"]]
            if not strategies:
                raise RuntimeError(decision["reason"] + "; no safe copy route available")
        return strategies

    def _file_strategies(self, is_native: bool) -> list:
        """The copy strategies to try, best-first for this configuration.

        There are three transfer MODES but only two distinct copy paths, and
        conflating them would mean calling a method that does not exist:

          server_side / link_flip   both take _sync_server_side -- files.copy
                         through a staging shared drive. No bytes cross this
                         host and native files stay native, so it is the ONLY
                         path that can move a Google Doc past its ~10 MB
                         export ceiling, because it never exports. link_flip
                         is that same path with the file briefly published to
                         anyone-with-the-link (see the `link_flip` property).
          download_upload  export/download then upload. Works where the
                         source user cannot copy but can read, and is the
                         only path when no staging drive can be created.

        They fail for genuinely different reasons, which is exactly why one
        failing says nothing about the other: 27 files that could not be
        exported can still be copied.

        The configured mode goes first. link_flip is never fallen back INTO
        -- publishing a file the operator did not agree to expose is not a
        recovery, it is a different decision made on their behalf.
        """
        if self.move:
            # Never a fallback either way: a copy leaves the source holding the file,
            # which is not what a move run was asked for -- and it is never fallen
            # back INTO, since it empties the source.
            return [("move", self._sync_move)]
        native_or_binary = (self._sync_native if is_native else self._sync_binary)
        order = [("server_side", self._sync_server_side),
                 ("download_upload", native_or_binary)]
        if self.settings.transfer_mode == "download_upload":
            order.reverse()
        if getattr(self.settings, "source_read_only", False):
            # A government source: not even an attempt at a copy made AS the source
            # user -- its credential holds no Drive write scope (config.__post_init__).
            order = [o for o in order if o[0] != "server_side"]
        # native_api LAST, and only for native files.
        #
        # Last because it rebuilds a document rather than moving one: it is
        # the most faithful thing available that neither exports nor writes
        # to the source, and still less faithful than either path above.
        # Reached when the export ceiling beat every format AND files.copy
        # was unavailable -- which is exactly the case that used to end in a
        # skip, with the file simply not migrating.
        if is_native:
            order.append(("native_api", self._sync_native_api))
        return order

    def _sync_native_api(self, item: dict, tgt_parent: str) -> None:
        """Rebuild a native file through its own API. Read-only on the source.

        spreadsheets.get returns cells, formulas and formats as JSON -- a
        paginated data read, not an export, so Google's 10 MB export ceiling
        does not apply to it at all. The rebuild runs against the TARGET's
        credential, so the source is only ever read: the structural
        guarantee config.py describes stays intact.
        """
        import native_api
        mime = item.get("mimeType") or ""
        if not native_api.can_rebuild(mime) or (
                mime == native_api.FORM and not getattr(self.settings, "migrate_forms", True)):
            self.db.log_audit(
                self.source_user, item["id"], "file", "SKIPPED_UNEXPORTABLE",
                _named(item, native_api.API_FIDELITY.get(mime, f"no API rebuild for {mime}")))
            self._bump("skipped")
            return

        kind = {native_api.SHEET: "sheets", native_api.FORM: "forms"}.get(mime, "docs")
        src_api = self.auth.api("source", kind, self.reader or self.source_user)
        tgt_api = self.auth.api("target", kind, self.target_user)
        # A Form's rebuild is many calls; each goes through the engine's retry (live,
        # dharan.gov.np: 3 of 9 Forms in one repair burst were lost to an unretried call).
        extra = ({"run": lambda req: self._retry(req.execute, label="forms", tenant="target")}
                 if mime == native_api.FORM else {})
        started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        try:
            tgt_id, note = native_api.REBUILDERS[mime](
                src_api, tgt_api, item["id"], item["name"], **extra)
        except Exception:
            self._discard_rebuild(item, mime, started)
            raise

        # Created at the API's own default location -- the user's root -- so
        # MOVE it rather than adding a parent. addParents alone leaves the
        # old parent attached, and Drive genuinely supports a file in two
        # folders, so the result is the document appearing both in My Drive
        # and in its proper folder, with no error anywhere.
        current = self._retry(lambda: self.tgt.files().get(
            fileId=tgt_id, fields="parents",
            supportsAllDrives=True).execute()).get("parents") or []
        with_carried_fallback(lambda b: self._retry(lambda: self.tgt.files().update(
            fileId=tgt_id, addParents=tgt_parent, body=b,
            removeParents=",".join(current) if current else None,
            fields="id", supportsAllDrives=True).execute()), carried_metadata(item))

        self.db.record_mapping(self.source_user, item["id"], tgt_id, "file",
                               parent_target_id=tgt_parent, source_name=item["name"])
        self.db.log_audit(self.source_user, item["id"], "file", "SUCCESS", note, modified_time=item.get("modifiedTime"))
        self._bump("files")
        self._bump("degraded_format")
        log.info("[%s] %s %s", self.source_user, item.get("name"), note)
        # A rebuild is always a brand-new file stamped with the rebuild's time; nothing in the create
        # carries the source's. Restored whether or not a later write happens (esc.mrc@, 9 Nov 2026:
        # two unshared Forms kept today's date).
        self._finish_item(item, tgt_id, comments=False, force_mtime_restore=True)

    # Skips another strategy CAN legitimately overturn: both mean "this
    # path cannot carry this file", not "this file must not be carried".
    # Everything else -- canDownload=false above all -- is a decision to
    # respect, not an error to route around.
    _RETRYABLE_SKIPS = ("SKIPPED_EXPORT_TOO_LARGE", "SKIPPED_UNEXPORTABLE")

    def _worth_another_strategy(self, item: dict) -> bool:
        """Did the last attempt fail in a way a different path could fix?"""
        row = self.db.get_audit(self.source_user, item["id"], "file")
        if row is None:
            # Nothing recorded: the strategy raised before it could log.
            return True
        status = row["status"]
        if (status == "FAILED" and (row["error_message"] or "").startswith(STRANDED_IN_STAGING)
                and item["id"] not in self._adopted_move_failed):
            # The copy is already on the target, in staging. Cascading to
            # download_upload delivered a SECOND copy within seconds and left
            # this one an orphan -- 128 of them on account 3. The item stays
            # FAILED for the retry (between passes, or repair) to adopt the
            # staged copy and move it; if THAT move fails too, it cascades.
            return False
        return status == "FAILED" or status in self._RETRYABLE_SKIPS

    def _sync_with_fallback(self, item: dict, tgt_parent: str,
                            is_native: bool) -> None:
        """Try each strategy until one lands the file.

        Success is read from the ledger rather than from a return value:
        every strategy records its own mapping, so "is there a mapping now"
        is the one signal that cannot disagree with what actually happened.

        Each failed attempt has already logged its own FAILED row and bumped
        `failed`. On recovery both are undone -- the audit row by an upsert
        (log_audit keys on user+item+type), the counter by a negative bump --
        because a file that arrived is not a failure, and leaving it counted
        as one is how a failure list stops being read.
        """
        _CURRENT_ITEM.set((self, item))
        attempts: list[str] = []
        # Count THIS file's failures locally, from its own audit rows.
        #
        # Two earlier attempts at this were wrong. Correcting by
        # len(attempts) assumed every attempt bumped `failed`, but an
        # attempt can record a SKIP instead -- that drove the counter to -1.
        # Snapshotting the shared counter instead was racy: files run
        # concurrently in a pool, so the delta picked up other files'
        # failures and a 5-file run reported 2.
        #
        # The audit row is per-file and cannot be confused with another
        # file's, which makes it the only signal here that is both exact and
        # thread-safe.
        local_failures = 0
        last_error = ""
        first_skip = ""
        strategies = self._strategies_for(item, is_native)
        if int(item.get("size") or 0) > self.settings.effective_upload_cap():
            # More than a whole day: only a server-side copy can carry it. Streamed, it
            # would need its size in disk on this host first.
            strategies = [s for s in strategies if s[0] == "server_side"]
        disk_full = False
        for name, fn in strategies:
            if disk_full and name not in ("server_side", "move"):
                continue      # no disk here: only Drive's own copy or move, which need none and lose nothing
            try:
                if name in ("server_side", "move"):
                    # Idempotent, and lazy: a download_upload run only pays
                    # for a staging drive if it actually needs to fall back.
                    self._ensure_staging_drive()
                fn(item, tgt_parent)
            except QuotaExhausted:
                raise
            except Exception as exc:      # noqa: BLE001 - try the next one
                log.warning("[%s] %s failed for %s: %s",
                            self.source_user, name, item.get("name"), exc)
                # Recorded, so it is never hidden behind an earlier strategy's skip (live:
                # a Form rebuild that raised read as "no export mapping").
                self.db.log_audit(self.source_user, item["id"], "file", "FAILED",
                                  f"{name}: {type(exc).__name__}: {str(exc)[:1500]}")
                self._bump("failed")      # uncounted, a person whose every file broke read as done, to be skipped from then on
                # This server's disk is full: no route is at fault. Drive's own server-side copy needs no disk and
                # still goes; a route that stages bytes here, or the lossy Docs API rebuild (a Doc without its images;
                # F-disk, 13 Dec 2026), does not. With none left the file stays FAILED for the retry once space is back.
                disk_full = disk_full or (isinstance(exc, OSError) and exc.errno == errno.ENOSPC)
            attempts.append(name)
            row = self.db.get_audit(self.source_user, item["id"], "file")
            if row is not None and row["status"] == "FAILED":
                local_failures += 1
                # The FIRST failure, not the last. The configured strategy's
                # reason is the one that explains the file -- "checksum
                # mismatch" says what to do; the fallback's subsequent
                # "insufficientPermissions" only says the second route was
                # never open either, which the strategy list already covers.
                if not last_error:
                    last_error = row["error_message"] or ""
            elif row is not None and row["status"] in self._RETRYABLE_SKIPS and not first_skip:
                first_skip = f"{row['status']}: {row['error_message'] or ''}"
            if not self.db.get_target_id(self.source_user, item["id"], "file") \
                    and not self._worth_another_strategy(item):
                # A deliberate skip, not a failure. canDownload=false is the
                # source telling us this user may not have the bytes, and
                # copying it by another route would be overriding that
                # decision rather than recovering from an error. Only
                # failures and the export ceiling earn a second attempt.
                return
            if self.db.get_target_id(self.source_user, item["id"], "file"):
                self.db.log_audit(self.source_user,item["id"],"transfer_route","SUCCESS",json.dumps({
                    "method":name,"mimeType":item.get("mimeType"),"adaptive":self.settings.transfer_mode=="adaptive", "fallback":len(attempts)>1}))
                if len(attempts) > 1:
                    if local_failures:
                        self._bump("failed", -local_failures)
                    self._bump("recovered_by_fallback")
                    # A route may be unsupported rather than broken (Forms have no export).
                    # Keep that reason as well as real failures for the error observer.
                    self.db.log_audit(self.source_user, item["id"], "fallback", "FALLBACK",
                                      f"{attempts[0]} -> {name}: {(last_error or first_skip or 'reason unavailable')[:200]}")
                    outcome = "failed" if local_failures else "could not carry it"
                    self.db.log_audit(
                        self.source_user, item["id"], "file", "SUCCESS",
                        f"copied by {name} after {', '.join(attempts[:-1])} "
                        f"{outcome}")
                    log.info("[%s] %s recovered %s after %s %s",
                             self.source_user, name, item.get("name"),
                             ", ".join(attempts[:-1]), outcome)
                return

        # Every route declined it for a reason no retry changes -- a Form or an Apps
        # Script project from a protected source: no export, no API rebuild, no
        # server-side copy (live, dharan.gov.np: 21 read FAILED). That is a skip, listed
        # for a person to recreate, not a failure the next run will retry forever.
        last = self.db.get_audit(self.source_user, item["id"], "file")
        if not local_failures and last is not None and (last["status"] or "").startswith("SKIPPED"):
            return
        # Every strategy is spent. The last one's FAILED row and counter
        # stand; the others were corrected only on the recovery path above,
        # so correct them here too -- one file that could not be copied is
        # one failure, not three.
        # One file that could not be copied is ONE failure, not one per
        # method tried.
        if local_failures > 1:
            self._bump("failed", -(local_failures - 1))
        elif local_failures == 0:
            self._bump("failed")
        # The strategy list is context, not a replacement for the cause.
        # Overwriting the real message made a checksum mismatch
        # indistinguishable from a permissions denial -- throwing away the
        # one line that says what to do about it.
        detail = f"every copy strategy failed ({', '.join(attempts)})"
        if last_error:
            detail = f"{last_error} [{detail}]"
        self.db.log_audit(self.source_user, item["id"], "file", "FAILED",
                          detail[:4000])

    # -- server-side copy path -------------------------------------------------
    @staticmethod
    def _staged_key(f: dict) -> tuple:
        # modifiedTime to the second: the copy pinned it to the source's own,
        # and the API may or may not echo milliseconds.
        return (f.get("name"), f.get("mimeType"), (f.get("modifiedTime") or "")[:19])

    def _index_staged(self) -> None:
        """What an earlier failed move left in the (reused) staging drive.

        A retry used to copy the file again, leaving the stranded copy as an
        orphan: account 3 has 128 of them in 64 staging drives. One listing
        per user, not per file -- the drive is normally empty.
        """
        token, seen = None, set()
        while True:
            resp = self._retry(lambda t=token: self.tgt.files().list(
                corpora="drive", driveId=self._staging_drive_id,
                includeItemsFromAllDrives=True, supportsAllDrives=True,
                q="trashed = false", pageSize=1000, pageToken=t,
                fields="nextPageToken,files(id,name,mimeType,modifiedTime,md5Checksum)",
            ).execute(), write=False)
            token = next_page_token(resp, token, seen, "Drive staging inventory")
            for f in resp.get("files", []):
                self._staged.setdefault(self._staged_key(f), []).append(f)
            if not token:
                return

    def _landed_copy(self, item: dict) -> dict | None:
        """A copy of this item already in the staging drive: asked before a copy is sent again
        after a timeout or a 5xx, when Google may have made it and only the reply was lost.
        Found by the source ID every copy carries (appProperties). Without it the retry made a
        second copy (smallbox stress, 22 Dec 2026: 7 duplicates at a 5% lost-reply rate)."""
        if not self._staging_drive_id or not item.get("_bitport_source_user"):
            return None
        q = ("trashed = false and appProperties has { key='bitportSourceId' and value='"
             + item["id"] + "' }")
        files = self._retry(lambda: self.tgt.files().list(       # a read can time out too
            corpora="drive", driveId=self._staging_drive_id, includeItemsFromAllDrives=True,
            supportsAllDrives=True, q=q, fields="files(id,md5Checksum)").execute(),
            write=False, label="drive.files.landed").get("files") or []
        if files:
            log.info("[%s] a copy of %s had landed before its reply was lost; adopting it",
                     self.source_user, item.get("name"))
        return files[0] if files else None

    def _take_staged(self, item: dict) -> dict | None:
        """A stranded staged copy of this item, claimed so no other worker
        takes it -- or None, and the caller copies as before."""
        with self._staging_lock:
            candidates = self._staged.get(self._staged_key(item)) or []
            for i, f in enumerate(candidates):
                if item.get("md5Checksum") and f.get("md5Checksum") != item["md5Checksum"]:
                    continue
                log.info("[%s] adopting stranded staged copy of %s instead of copying "
                         "again", self.source_user, item.get("name"))
                return candidates.pop(i)
        return None

    def _sync_server_side(self, item: dict, tgt_parent: str) -> None:
        """
        Two hops, no bytes through this host:

          1. as the SOURCE user, files.copy into the target org's staging
             shared drive -- Google moves the bytes internally;
          2. as the TARGET user, move that copy out of the staging drive into
             its final My Drive parent, which makes the target user its owner.

        A file stranded between the two hops (copy succeeded, move did not) is
        left in the staging drive and picked up by the next run, which is why
        teardown refuses to delete a non-empty staging drive.
        """
        size = int(item.get("size") or 0)
        relay_above = int(os.getenv("RELAY_ABOVE_BYTES", "0") or 0)
        if relay_above and size >= relay_above and item.get("md5Checksum"):
            import drive_relay
            if drive_relay.client():
                # Google's daily limit counts the bytes the SOURCE copies, not uploads: a big file uploaded through the
                # relay leaves the allowance for many small copies (cloud VM plan, route 3, 7 Dec 2026).
                self._upload_streamed(item, tgt_parent, "", daily_cap=False)
                return
        # Native files report no size; they still consume target storage, but
        # there is nothing to reserve against up front.
        try:
            src, quota = self._copier(size)
        except QuotaExhausted:
            if size <= self.settings.effective_upload_cap():
                raise
            # Bigger than a day, and every account that could take it has copied
            # something today: listed, and the rest of the drive goes on.
            self._upload_streamed(item, tgt_parent, "and every account that could copy it "
                                                    "has copied something today")
            return

        body = {"name": item["name"], "parents": [self._staging_drive_id]}
        # This call is made as the SOURCE user: starred is per user, so it would star the
        # copy for them. It is set as the target in the move (_out_of_staging). So is
        # writersCanShare: the copy lands in a SHARED drive, which refuses it (403
        # teamDrivesSharingRestrictionNotAllowed -- finance@, 9 Nov 2026: the whole copy failed and
        # the file went the slow way).
        body.update({k: v for k, v in carried_metadata(item).items() if k not in ("starred", "writersCanShare")})
        # copy() does not carry modifiedTime across on its own.
        if item.get("modifiedTime"):
            body["modifiedTime"] = item["modifiedTime"]
        # Only on the copy: an update cannot set it afterwards.
        if item.get("createdTime"):
            body["createdTime"] = item["createdTime"]

        # link_flip: publish the source file for the duration of the copy.
        #
        # The ACL is read and written to the ledger before anything is exposed
        # (link_transfer.save_acl), so a crash between here and the restore
        # below is recoverable with `link_transfer.py --restore` from a later
        # process. Without that ordering the file would be left public with no
        # record of what its sharing had been.
        flipped = False
        if self.link_flip and not self.settings.dry_run:
            try:
                import link_transfer

                link_transfer.ensure_schema(self.db)
                link_transfer.flip_to_public(self.src, self.db,
                                             self.source_user, item)
                flipped = True
            except Exception as exc:  # noqa: BLE001
                # Could not record the ACL, so the file was not exposed. Fail
                # this item rather than proceeding without a way back.
                self.db.log_audit(self.source_user, item["id"], "file", "FAILED",
                                  f"link_flip could not record the ACL: {exc}")
                self._bump("failed")
                if size:
                    quota.refund(size)
                return

        adopted = self._take_staged(item)
        try:
            while True:
                try:
                    copied = adopted or with_carried_fallback(lambda b: self._retry(
                        lambda: failpoints.hit("drive.copy.landed", src.files().copy(
                            fileId=item["id"], body=b, supportsAllDrives=True,
                            fields="id,md5Checksum",
                        ).execute(), user=self.source_user), label="drive.files.copy", tenant="source",
                        before_retry=lambda: self._landed_copy(item)), body)
                    break
                except (PermanentAPIError, RuntimeError) as exc:
                    # Google's own daily cap reads exactly like a rate limit (403
                    # userRateLimitExceeded, "User rate limit exceeded.", no Retry-After;
                    # live, 2026-10-09) and differs only in not clearing through the
                    # whole retry ladder. The account also spends it outside this count,
                    # so it is spent for today and the next one with room copies the
                    # file -- or nobody has room and the run stops (QuotaExhausted).
                    capped = bool(size) and "userRateLimitExceeded" in str(exc)
                    if capped and size > self.settings.effective_upload_cap():
                        # Refused even to an account that had copied nothing today: the
                        # next one would be too, so none is spent on it.
                        quota.refund(size)
                        tried = quota.target_user if self.copiers else self.source_user
                        # "Charged", not "copied": a manager's own My Drive copies
                        # count under its user pair, not here.
                        self._upload_streamed(item, tgt_parent, "and Google refused it even "
                                              "from an account with nothing charged to it "
                                              f"today (tried as {tried})")
                        return
                    if not (capped and self.copiers):
                        raise
                    quota.refund(size)
                    quota.exhaust()
                    log.warning("[%s] Google refused %s's copies for today; the next "
                                "account takes over", self.source_user, quota.target_user)
                    src, quota = self._copier(size)
        except (PermanentAPIError, RuntimeError) as exc:
            if size:
                quota.refund(size)
            self.db.log_audit(self.source_user, item["id"], "file", "FAILED",
                              f"server-side copy failed: {exc}")
            self._bump("failed")
            return
        finally:
            # Restore in a finally: a failed copy must not leave the file
            # public. Anything that cannot be restored stays in the audit list
            # rather than being forgotten.
            if flipped:
                try:
                    import link_transfer

                    for row in link_transfer.outstanding(self.db):
                        if row["file_id"] == item["id"]:
                            link_transfer.restore_one(self.src, self.db, row)
                            break
                except Exception as exc:  # noqa: BLE001
                    log.error("[%s] link_flip restore failed for %s: %s — run "
                              "link_transfer.py --restore",
                              self.source_user, item["id"], exc)

        copy_id = copied["id"]

        # Binary integrity is checkable here; native files have no md5 at all.
        # The A/B (Phase A server_side vs Phase B link_flip) verified checksums
        # as part of the comparison; with that over, a mismatch is a warning,
        # not a failure -- copy() preserves bytes by contract, so a mismatch
        # means the source file changed between listing and copy (a delta, not
        # corruption). Re-enable VERIFY_SERVER_SIDE_MD5 to fail on mismatch.
        if item.get("md5Checksum") and copied.get("md5Checksum") \
                and copied["md5Checksum"] != item["md5Checksum"]:
            if self.settings.verify_server_side_md5:
                if size:
                    quota.refund(size)
                self.db.log_audit(self.source_user, item["id"], "file", "FAILED",
                                  "checksum mismatch after server-side copy")
                self._bump("failed")
                return
            log.warning("[%s] md5 mismatch after server-side copy of %s "
                        "(source changed mid-copy?): %s != %s",
                        self.source_user, item["name"],
                        copied["md5Checksum"], item["md5Checksum"])

        staged = None
        if os.getenv("DRIVE_FINISH_IN_STAGING", "0").lower() in ("1", "true", "yes") and not self.settings.dry_run:
            staged = self._finish_in_staging(item, copy_id)
        try:
            moved = self._out_of_staging(item, copy_id, tgt_parent)
        except (PermanentAPIError, RuntimeError) as exc:
            if size:
                quota.refund(size)
            # Deliberately not deleting the stranded copy: the next run finds
            # it in the staging drive, and losing bytes is worse than a retry.
            if adopted:
                # Adopted and STILL would not move: let the cascade deliver it
                # another way rather than leave it stuck (the copy stays behind).
                self._adopted_move_failed.add(item["id"])
            else:
                # A fresh copy is now stranded: index it for the retry to adopt.
                with self._staging_lock:
                    self._staged.setdefault(self._staged_key(item), []).append(
                        {"id": copy_id, "md5Checksum": copied.get("md5Checksum")})
            self.db.log_audit(
                self.source_user, item["id"], "file", "FAILED",
                f"{STRANDED_IN_STAGING}: {exc}",
            )
            self._bump("failed")
            return

        self._landed(item, copy_id, tgt_parent, moved, bytes_moved=size, staged=staged)

    def _out_of_staging(self, item: dict, file_id: str, tgt_parent: str) -> dict:
        """The second hop, as the TARGET account: out of the staging drive into its
        place -- in a My Drive that makes the target user the owner -- carrying the
        source's modifiedTime and metadata in the same call. Raises if it would not."""
        body = {}
        if item.get("modifiedTime"):
            body["modifiedTime"] = item["modifiedTime"]
        # Set here, as the target user, in the move it already makes: no extra call --
        # except writersCanShare, which Drive judges while the file is still in the shared
        # staging drive and refuses (403 teamDrivesSharingRestrictionNotAllowed; the fallback
        # then dropped it AND appProperties, 9 Nov 2026). It is set once the file is in My Drive.
        carried = carried_metadata(item)
        after = {k: carried.pop(k) for k in ("writersCanShare",) if k in carried}
        body.update(carried)
        moved = with_carried_fallback(lambda b: self._retry(lambda: self.tgt.files().update(
            fileId=file_id, addParents=tgt_parent, removeParents=self._staging_drive_id,
            body=b or None, supportsAllDrives=True, fields="id,modifiedTime",
        ).execute(), label="drive.files.move"), body)
        if after:
            if item.get("modifiedTime"):
                after["modifiedTime"] = item["modifiedTime"]
            try:
                moved = self._retry(lambda: self.tgt.files().update(
                    fileId=file_id, body=after, supportsAllDrives=True, fields="id,modifiedTime",
                ).execute(), label="drive.files.update.carried")
            except (PermanentAPIError, RuntimeError) as exc:      # the file is in place; a setting is not worth it
                log.warning("[%s] %s: could not set %s after the move: %s", self.source_user,
                            item.get("name"), ",".join(after), exc)
        return moved

    def _landed(self, item: dict, target_id: str, tgt_parent: str, moved: dict | None,
                bytes_moved: int = 0, note: str = "", comments: bool = True,
                staged: dict | None = None) -> None:
        """Record a file that reached its place on the target, then finish it."""
        self.db.record_mapping(self.source_user, item["id"], target_id, "file",
                               parent_target_id=tgt_parent, source_name=item["name"])
        self.db.log_audit(self.source_user, item["id"], "file", "SUCCESS", note,
                          modified_time=item.get("modifiedTime"), bytes_moved=bytes_moved)
        self._bump("files")
        if self.settings.rewrite_drive_links and item.get("mimeType") in _NATIVE_KIND:
            self._pending_native.append((item, target_id))
            self.db.mark_links_pending(self.source_user, item["id"])
        # Found by the item-by-item tally: a native Doc/Sheet copied server-side
        # keeps the COPY's time whatever the copy and the move ask for (live: a
        # quarter of files on a 300-user run, every one unshared and uncommented,
        # so nothing after the move ever restored it). The move says what Drive
        # kept -- free, already asked for -- so a mismatch forces the restore.
        kept = (moved or {}).get("modifiedTime") or ""
        want = item.get("modifiedTime") or ""
        self._finish_item(item, target_id, comments=comments, staged=staged,
                          force_mtime_restore=bool(want and kept and kept[:19] != want[:19]))

    # -- move: the file itself, not a copy ------------------------------------------------
    def _mover(self):
        """Who moves a file out of the source: its owner -- for a shared drive, a Manager
        (only a Manager may move a shared drive's files to another organisation) --
        allowed exactly one write, a move into this run's staging drive."""
        from auth import allow_copy_into
        who = (self.copiers or [self.reader or self.source_user])[0]
        if self.copiers:
            with self._staging_lock:
                self._grant_staging_locked(who)
        return allow_copy_into(self.auth.source_drive(who), self._staging_drive_id, moves=True)

    def _sync_move(self, item: dict, tgt_parent: str) -> None:
        """Move the file itself to the target, keeping its id, revisions and comments.

        Hop 1, its owner moves it out of the source into the target's staging drive;
        hop 2, the target account moves it into place (_out_of_staging), as a copy is.
        No byte is copied, so the 750 GB a day does not apply (measured on the sandbox
        pair: a move is never charged). The source no longer holds it afterwards --
        and the walk can no longer find it, which is why its MOVE_PENDING row is written
        before it leaves: a run that stops between the hops is finished by the next
        (_resume_moves). Needs the source admin to let content leave the organisation
        ("Distributing content outside of ..."); move_preflight checks before a run."""
        fid = item["id"]
        pending = json.dumps({"parent": tgt_parent, "item": item}, default=str)
        self.db.log_audit(self.source_user, fid, "file", MOVE_PENDING, pending)
        try:
            self._retry(lambda: failpoints.hit("drive.moved_out", self._mover().files().update(
                fileId=fid, addParents=self._staging_drive_id,
                removeParents=",".join(item.get("parents") or []),
                supportsAllDrives=True, fields="id").execute(), user=self.source_user),
                label="drive.files.move_out", tenant="source")
        except (PermanentAPIError, RuntimeError) as exc:
            # A lost response can hide a move that happened: ask where it is first.
            if not self._in_staging(fid):
                hint = (f" -- the source admin's tenant needs {MOVE_OUT_NEEDS}"
                        if "insufficientFilePermissions" in str(exc) else "")
                self.db.log_audit(self.source_user, fid, "file", "FAILED",
                                  f"move refused: {exc}{hint}")
                self._bump("failed")
                return
        self._place_moved(item, tgt_parent)

    def _place_moved(self, item: dict, tgt_parent: str) -> None:
        """Hop 2 for a file already moved out of the source, then record and finish it.
        Failing, its MOVE_PENDING row stays: the next run finishes it."""
        fid = item["id"]
        try:
            moved = self._out_of_staging(item, fid, tgt_parent)
        except (PermanentAPIError, RuntimeError) as exc:
            log.warning("[%s] %s left the source but is not in place yet (%s); the next "
                        "run finishes it", self.source_user, item.get("name"), exc)
            self._bump("failed")
            return
        # Its own comments came with it: copying them again would double every one.
        self._landed(item, fid, tgt_parent, moved, bytes_moved=int(item.get("size") or 0),
                     note="moved", comments=False)

    def _target_parents(self, fid: str) -> list[str]:
        """Where the target account sees this file -- nothing while it is still on the source."""
        try:
            f = self._retry(lambda: self.tgt.files().get(
                fileId=fid, fields="parents", supportsAllDrives=True).execute(), write=False)
        except (PermanentAPIError, RuntimeError):
            return []
        return f.get("parents") or []

    def _in_staging(self, fid: str) -> bool:
        return self._staging_drive_id in self._target_parents(fid)

    def _resume_moves(self) -> None:
        """Finish every move a stopped run left between its hops."""
        rows = self.db.conn.execute(
            "SELECT item_id, error_message FROM audit_log WHERE source_user=? "
            "AND item_type='file' AND status=?", (self.source_user, MOVE_PENDING)).fetchall()
        for r in rows:
            try:
                want = json.loads(r["error_message"] or "{}")
            except ValueError:
                continue
            item, parent = want.get("item") or {}, want.get("parent")
            if item.get("id") != r["item_id"] or not parent:
                continue
            where = self._target_parents(item["id"])
            if self._staging_drive_id in where:
                log.info("[%s] finishing the move of %s", self.source_user, item.get("name"))
                self._place_moved(item, parent)
            elif parent in where:
                # In place already; only the record was lost.
                self._landed(item, item["id"], parent, None, note="moved", comments=False,
                             bytes_moved=int(item.get("size") or 0))
            # Neither: still on the source (the walk moves it again), or in another
            # shared drive's staging drive (that drive's run finishes it).

    def _upload_streamed(self, item: dict, tgt_parent: str, why: str, daily_cap: bool = True) -> None:
        """A file bigger than any account may COPY in a day goes up as one UPLOAD: Google
        lets an upload already under way finish past its 750 GB (its own help; the account
        then uploads nothing more that day). Read from the source by byte range a chunk at
        a time and written straight into one resumable upload as the target -- nothing on
        this host's disk, one chunk in memory, and a retry resumes the same upload where
        Google says it stopped. Every byte crosses this host twice: hours per terabyte.
        ponytail: one chunk at a time; reading the next while this one uploads would
        nearly double the rate, if it ever matters. Refused for today, the file is left
        OVER_DAILY_CAP and the next run tries again."""
        size = int(item.get("size") or 0)

        def fetch(start: int, end: int) -> bytes:
            def get():
                req = self.src.files().get_media(fileId=item["id"], supportsAllDrives=True)
                req.headers["Range"] = f"bytes={start}-{end}"
                return req.execute()
            return self._retry(get, label="drive.files.get_media", write=False, tenant="source")

        media = _RangedUpload(fetch, size, item.get("mimeType") or "application/octet-stream")
        body = {"name": item["name"], "parents": [tgt_parent]}
        for k in ("modifiedTime", "createdTime"):
            if item.get(k):
                body[k] = item[k]
        body.update(carried_metadata(item))

        def upload(b):
            req = self.tgt.files().create(body=b, media_body=media, supportsAllDrives=True,
                                          fields="id,md5Checksum,modifiedTime")
            return self._retry(req.execute, label="drive.files.create")   # same request: resumes

        import drive_relay
        relay = drive_relay.client()
        if relay:
            # Another host with a fast line moves the bytes (drive_relay.py); this one keeps the ledger.
            def upload(b):      # noqa: F811 - the relay replaces the local stream
                return relay(item, b, self.source_user, self.target_user)

        log.info("[%s] %s: streaming it through %s, nothing on disk (%s GB)%s",
                 self.source_user, item.get("name"), "the relay" if relay else "this host", f"{size / 1024 ** 3:,.1f}",
                 " -- too big to copy in a day" if daily_cap else "")
        try:
            result = with_carried_fallback(upload, body)
        except (PermanentAPIError, RuntimeError) as exc:
            if daily_cap and "userRateLimitExceeded" in str(exc):
                self._over_daily_cap(item, f"{why}, and the target could not upload it today "
                                           "either. The next run tries again")
            else:
                self.db.log_audit(self.source_user, item["id"], "file", "FAILED",
                                  f"upload through this host failed: {exc}")
                self._bump("failed")
            return
        if item.get("md5Checksum") and result.get("md5Checksum") != item["md5Checksum"]:
            try:
                self._retry(lambda: self.tgt.files().delete(fileId=result["id"],
                                                             supportsAllDrives=True).execute())
            except (PermanentAPIError, RuntimeError):
                pass
            self.db.log_audit(self.source_user, item["id"], "file", "FAILED",
                              "checksum mismatch after uploading it through this host")
            self._bump("failed")
            return
        if daily_cap and not self.server_side:
            # This guard paces the target's own uploads in this mode, and Google lets it
            # upload nothing more today. (Server-side, it paces the SOURCE's copies.)
            self.quota.exhaust()
        self._landed(item, result["id"], tgt_parent, result, bytes_moved=size,
                     note=(f"uploaded through this host: more than one account may copy in a day, {why}"
                           if daily_cap else "streamed through this host, nothing staged on disk"))

    def _over_daily_cap(self, item: dict, why: str) -> None:
        """Leave a file bigger than one account's daily allowance for a person (or the
        next run), named, with the rest of the run going on. The first sentence is
        what the list shows, so nothing in it may contain a full stop."""
        gb = int(item.get("size") or 0) // 1024 ** 3
        self.db.log_audit(self.source_user, item["id"], "file", OVER_DAILY_CAP, _named(
            item, f"{gb:,} GB, more than one account may copy in a day, {why}. To move it by "
                  "hand, download it and upload it to the target (an upload past the limit "
                  "is allowed to finish), or use Google's Domain Transfer"))
        self._bump("skipped")

    def _download_flagged_too(self, item: dict):
        """Download a file's bytes -- and one Google has flagged as possibly harmful
        ("cannotDownloadAbusiveFile") with its warning acknowledged, which is still a read,
        recorded so the report can name it (live, dharan.gov.np: 6 files; the operator chose
        to copy them). COPY_FLAGGED_FILES=false leaves them FAILED instead."""
        try:
            return self._download_via(lambda: self.src.files().get_media(fileId=item["id"]))
        except (PermanentAPIError, RuntimeError) as exc:
            if "cannotDownloadAbusiveFile" not in str(exc) or not getattr(
                    self.settings, "copy_flagged_files", True):
                raise
        got = self._download_via(lambda: self.src.files().get_media(
            fileId=item["id"], acknowledgeAbuse=True))
        self.db.log_audit(self.source_user, item["id"], "flagged_file", "COPIED_FLAGGED", _named(
            item, "Google flags this file as possibly harmful; copied with its warning acknowledged"))
        log.warning("[%s] %s is flagged by Google as possibly harmful -- copied with the warning "
                    "acknowledged", self.source_user, item.get("name"))
        return got

    def _sync_binary(self, item: dict, tgt_parent: str) -> None:
        size = int(item.get("size") or 0)
        self.quota.reserve(size)   # QuotaExhausted propagates and halts the user
        import drive_relay
        if size >= STREAM_ABOVE_BYTES or (size and drive_relay.client()):
            # A large file is never staged on disk: live, dharan -> s., four 2.4-3.4 GB files
            # downloading at once held 11 GB of a 38 GB disk, and an earlier full disk failed
            # every ledger write. Streamed by byte range straight into the upload instead.
            self._upload_streamed(item, tgt_parent, "", daily_cap=False)
            return

        try:
            path, _ = self._download_flagged_too(item)
        except (PermanentAPIError, RuntimeError) as exc:
            self.quota.refund(size)
            self.db.log_audit(self.source_user, item["id"], "file", "FAILED", str(exc))
            self._bump("failed")
            return

        body = {"name": item["name"], "parents": [tgt_parent]}
        if item.get("modifiedTime"):
            body["modifiedTime"] = item["modifiedTime"]
        # Same reason as the native path: without it every file claims to
        # have been created on migration day.
        if item.get("createdTime"):
            body["createdTime"] = item["createdTime"]
        body.update(carried_metadata(item))
        try:
            media = MediaFileUpload(path, mimetype=item.get("mimeType"),
                                    resumable=size > LARGE_UPLOAD_THRESHOLD)
            result = with_carried_fallback(lambda b: self._retry(lambda: failpoints.hit(
                "drive.copy.landed", self.tgt.files().create(
                    body=b, media_body=media, fields="id,md5Checksum",
                    supportsAllDrives=True,
                ).execute(), user=self.source_user), label="drive.files.create"), body)
        except (PermanentAPIError, RuntimeError) as exc:
            self.quota.refund(size)
            self.db.log_audit(self.source_user, item["id"], "file", "FAILED", str(exc))
            self._bump("failed")
            return
        finally:
            self._cleanup(path)

        if item.get("md5Checksum") and result.get("md5Checksum") != item.get("md5Checksum"):
            self.quota.refund(size)
            self.db.log_audit(self.source_user, item["id"], "file", "FAILED",
                              "checksum mismatch after transfer")
            self._bump("failed")
            return

        tgt_id = result["id"]
        self.db.record_mapping(self.source_user, item["id"], tgt_id, "file",
                               parent_target_id=tgt_parent, source_name=item["name"])
        self.db.log_audit(self.source_user, item["id"], "file", "SUCCESS",
                          modified_time=item.get("modifiedTime"), bytes_moved=size)
        self._bump("files")
        self._finish_item(item, tgt_id)

    def _export_within_ceiling(self, item: dict, export_mime: str):
        """Export in the best format that fits under Google's ceiling.

        The 10 MB cap is on the representation Google BUILDS, not on the
        file, and those differ enormously: a text-heavy Doc that is 12 MB as
        .docx is often 2 MB as .odt and a few hundred KB as .html. Trying
        the next format down costs one call and rescues files that would
        otherwise not migrate at all -- with no new scope and nothing
        written to the source.

        Returns (path, size, mime, note) or None. The note is recorded on
        the file: "migrated" and "migrated as HTML with layout flattened"
        are different claims, and a verification that cannot tell them apart
        is not a verification.
        """
        import native_api
        attempts = [(export_mime, "")] + [
            (mime, note) for mime, _ext, note in native_api.alt_formats(item["mimeType"])]
        last_exc = None
        for mime, note in attempts:
            try:
                path, size = self._download_via(
                    lambda: self.src.files().export_media(
                        fileId=item["id"], mimeType=mime))
            except (PermanentAPIError, RuntimeError) as exc:
                last_exc = exc
                if "exportSizeLimitExceeded" not in str(exc):
                    raise
                continue          # too big in this format; try a smaller one
            if size <= self.settings.export_size_limit:
                return path, size, mime, note
            # Google built it but it is over the ceiling -- the same
            # condition, noticed by us instead of by them.
            self._cleanup(path)
        if last_exc is not None:
            log.debug("[%s] every export format exceeded the ceiling for %s",
                      self.source_user, item.get("name"))
        return None

    def _sync_native(self, item: dict, tgt_parent: str) -> None:
        export_mime, _ext = EXPORT_MIME_MAP.get(item["mimeType"], (None, None))
        if item.get("mimeType") == DOC_RTF_FOR and self._image_free(item):
            export_mime = "application/rtf"
        if not export_mime:
            self.db.log_audit(self.source_user, item["id"], "file",
                              "SKIPPED_UNEXPORTABLE", _named(item, f"no export mapping for {item['mimeType']}"))
            self._bump("skipped")
            return

        got = None
        try:
            got = self._export_within_ceiling(item, export_mime)
        except (PermanentAPIError, RuntimeError) as exc:
            self.db.log_audit(self.source_user, item["id"], "file", "FAILED", str(exc))
            self._bump("failed")
            return
        if got is None:
            # No format fitted. Recorded as a SKIP, not a failure: this is a
            # documented Google ceiling that no retry, scope or quota
            # changes -- and it is in _RETRYABLE_SKIPS, so the cascade still
            # offers it to files.copy, which never exports at all.
            import native_api
            tried = ", ".join(
                [".docx/.xlsx/.pptx"]
                + [ext for _m, ext, _n in native_api.alt_formats(item["mimeType"])])
            self.db.log_audit(
                self.source_user, item["id"], "file",
                "SKIPPED_EXPORT_TOO_LARGE",
                _named(item, f"every export format exceeded the ~10 MB ceiling (tried "
                f"{tried}). Not retryable by export -- the cascade will try "
                f"files.copy, which never exports. Failing that, "
                f"download it by hand from the Drive web UI, which uses a "
                f"different path and is not capped."[:400]))
            self._bump("skipped")
            return
        path, size, export_mime, fidelity_note = got

        # Asked now, while the export is in hand: finding out later would
        # mean re-exporting every native file instead of only the ones that
        # mention an id.
        had_ref = False
        if self.settings.rewrite_drive_links:
            try:
                import link_rewrite
                with open(path, "rb") as fh:
                    had_ref = link_rewrite.has_drive_ref(fh.read())
            except Exception:      # noqa: BLE001 - a missed rewrite, not a failure
                had_ref = False

        body = {"name": item["name"], "mimeType": item["mimeType"], "parents": [tgt_parent]}
        if item.get("modifiedTime"):
            body["modifiedTime"] = item["modifiedTime"]
        # createdTime as well as modifiedTime. Drive accepts it on create,
        # and without it every migrated file claims to have been created on
        # migration day -- which breaks sort-by-created, "what did we have
        # before the merger", and any retention reasoning that starts from
        # a file's age. modifiedTime was already restored; this was simply
        # never asked for.
        if item.get("createdTime"):
            body["createdTime"] = item["createdTime"]
        body.update(carried_metadata(item))
        try:
            self._strip_exported_comments(path)
            media = MediaFileUpload(path, mimetype=export_mime,
                                    resumable=size > LARGE_UPLOAD_THRESHOLD)
            result = with_carried_fallback(lambda b: self._retry(lambda: failpoints.hit(
                "drive.copy.landed", self.tgt.files().create(
                    body=b, media_body=media, fields="id,modifiedTime", supportsAllDrives=True,
                ).execute(), user=self.source_user)), body)
        except (PermanentAPIError, RuntimeError) as exc:
            self.db.log_audit(self.source_user, item["id"], "file", "FAILED", str(exc))
            self._bump("failed")
            return
        finally:
            self._cleanup(path)

        tgt_id = result["id"]
        # Measured directly against Drive: importing uploaded bytes INTO a native format
        # (this is that conversion -- export_mime is not item["mimeType"]) does not honour
        # modifiedTime in the create call at all, unlike a plain upload or a bare create,
        # which do. The response already names what Drive actually kept, so this costs no
        # extra call -- the same trick _restore_modified_time's own response check uses.
        # _finish_item's restore is skipped when nothing else writes to the file afterward
        # (no grants, no comments), which is exactly the set of files this silently affected:
        # confirmed live, several of a real migration's files carried the migration's own
        # timestamp with nothing in the ledger to explain it, because nothing had ever
        # written to them a second time to trigger the correction.
        stuck = (result.get("modifiedTime") or "")[:19]
        wanted = (item.get("modifiedTime") or "")[:19]
        needs_restore = bool(wanted) and stuck != wanted
        self.db.record_mapping(self.source_user, item["id"], tgt_id, "file",
                               parent_target_id=tgt_parent, source_name=item["name"])
        self.db.log_audit(self.source_user, item["id"], "file", "SUCCESS",
                          fidelity_note or "",
                          modified_time=item.get("modifiedTime"), bytes_moved=size)
        if fidelity_note:
            # Migrated, but not in its preferred form. Counted separately so
            # "500 files migrated" does not quietly include 12 that are now
            # flat text.
            self._bump("degraded_format")
            log.info("[%s] %s migrated as %s", self.source_user,
                     item.get("name"), fidelity_note)
        self._bump("files")
        if self.settings.rewrite_drive_links and item["mimeType"] in _NATIVE_KIND:
            # The import is a native copy: its links are checked and repointed in
            # place after the walk, as for every server-side copy -- whatever the
            # export showed. Google's RTF export splits a plain-text URL into one run
            # per word (runs 8 and 9: "https", "docs", ...), so neither has_drive_ref
            # nor a byte rewrite sees it, and a second import would lose the
            # realigned styles again.
            self._pending_native.append((item, tgt_id))
            self.db.mark_links_pending(self.source_user, item["id"])
        elif had_ref and self.settings.rewrite_drive_links:
            # Queued, not rewritten here. This file may reference a document
            # that has not migrated yet -- a Sheet's IMPORTRANGE pointing at
            # next week's folder is ordinary -- so the mapping it needs does
            # not exist until the whole tree is done.
            self._pending_link_rewrites.append((item, tgt_id, export_mime))
        if _NATIVE_KIND.get(item["mimeType"]) in ("docs", "sheets"):
            needs_restore = self._after_round_trip(item, tgt_id) or needs_restore
        self._finish_item(item, tgt_id, force_mtime_restore=needs_restore)

    @staticmethod
    def _strip_exported_comments(path: str) -> None:
        """An Office export carries the file's comments and the import recreates them under their source-domain
        authors, which the target can neither delete nor match; the comment pass posts the faithful copies
        (office_strip)."""
        import office_strip
        with open(path, "rb") as fh:
            data = fh.read()
        clean = office_strip.strip_comments(data)
        if clean is not data:
            with open(path, "wb") as fh:
                fh.write(clean)

    def _after_round_trip(self, item: dict, tgt_id: str) -> bool:
        """A native rebuilt from an Office export: put back the styles the round trip loses (native_styles). Runs
        after every import of the file -- the link rewrite re-imports it. Never fails the file. Returns whether
        it wrote."""
        import native_styles
        kind = _NATIVE_KIND[item["mimeType"]]
        try:
            def paced(fn, op="read"):
                _native_project_limiter(kind, op).acquire()
                return self._retry(fn, label=f"{kind}.realign")
            return native_styles.realign(kind, self.auth.api("source", kind, self.reader or self.source_user),
                                         self.auth.api("target", kind, self.target_user), item["id"], tgt_id,
                                         paced) > 0
        except Exception as exc:      # noqa: BLE001 - the file migrated; the style check will name what is left
            log.warning("[%s] could not realign styles on %s: %s", self.source_user, item.get("name"), exc)
            return False
        finally:
            content_written(self.db, self.source_user, item["id"])

    def _rewrite_pending_links(self) -> None:
        """Point migrated documents at their migrated neighbours.

        A Sheet's IMPORTRANGE, a Doc's hyperlink and a cell's HYPERLINK()
        all name a file by its Drive id. Those ids change, so a document
        that arrives perfectly still reads from the SOURCE tenant -- and
        keeps reading from it, which is worse than breaking, because it
        looks fine until the source is torn down.

        Gmail and Calendar have rewritten these since they were written
        (rewrite_raw, rewrite_text). Drive files themselves did not, because
        the content is inside an OOXML package rather than in a body string.

        Runs at the end of the user, when every id is known. Re-exports
        rather than holding every file on disk: only files that mentioned an
        id at all get here, which on a real corpus is a small fraction.
        """
        if not self._pending_link_rewrites:
            return
        import link_rewrite
        fixed = 0
        for item, tgt_id, export_mime in self._pending_link_rewrites:
            if getattr(self.settings, "_background_delta", False) and shutdown_requested():
                return
            try:
                path, _size = self._download_via(
                    lambda: self.src.files().export_media(
                        fileId=item["id"], mimeType=export_mime))
            except Exception as exc:      # noqa: BLE001
                log.debug("[%s] re-export for link rewrite failed on %s: %s",
                          self.source_user, item.get("name"), exc)
                continue
            try:
                with open(path, "rb") as fh:
                    data = fh.read()
                out, hits = (link_rewrite.rewrite_text(data.decode("latin-1"), self.db.target_for_source_id)
                             if export_mime in ("application/rtf", "text/html") else (None, None))
                if out is not None:
                    out = out.encode("latin-1")
                else:
                    out, hits = link_rewrite.rewrite_zip(
                    data, self.db.target_for_source_id)
                if not hits:
                    # Every id in it pointed outside this migration. Leaving
                    # it alone is right: an unmapped id is a file that did
                    # not move, and inventing a target for it would break a
                    # link that currently works.
                    continue
                import office_strip
                out = office_strip.strip_comments(out)
                with open(path, "wb") as fh:
                    fh.write(out)
                media = MediaFileUpload(path, mimetype=export_mime,
                                        resumable=len(out) > LARGE_UPLOAD_THRESHOLD)
                self._retry(lambda: self.tgt.files().update(
                    fileId=tgt_id, media_body=media, fields="id",
                    supportsAllDrives=True).execute())
                if _NATIVE_KIND.get(item.get("mimeType")) in ("docs", "sheets"):
                    self._after_round_trip(item, tgt_id)     # a re-import loses the restored styles again
                self.db.log_audit(self.source_user, item["id"], "link_rewrite",
                                  "SUCCESS", f"{hits} Drive link(s) repointed")
                self._restore_modified_time(tgt_id, item, hits, late_bump=True)     # re-uploading content moved it
                fixed += hits
                self._bump("links_rewritten", hits)
            except Exception as exc:      # noqa: BLE001
                # The file itself migrated. A failed rewrite leaves it
                # pointing at the source, which is recorded rather than
                # raised: losing the whole user over a stale link would be
                # the worse trade.
                self.db.log_audit(self.source_user, item["id"], "link_rewrite",
                                  "FAILED", str(exc)[:200])
            finally:
                self._cleanup(path)
        if fixed:
            log.info("[%s] repointed %d Drive link(s) inside migrated files",
                     self.source_user, fixed)

    def _rewrite_native_links(self) -> None:
        """The server-side counterpart of _rewrite_pending_links. A server-side copy is
        native -- that is its point -- so its links are repointed in place through each
        app's own API on the TARGET copy (link_rewrite.rewrite_native), not through an
        export and re-upload, which would be the Office round trip it exists to avoid.
        Writes on the target only."""
        if not self._pending_native:
            return
        import link_rewrite
        mine: dict = {}       # this user's own per-minute quota, per (API, read|write)
        mine_lock = threading.Lock()

        def pace(kind: str, op: str) -> None:
            with mine_lock:
                lim = mine.setdefault((kind, op), RateLimiter(_native_rate(kind, op, 0)))
            lim.acquire()
            _native_project_limiter(kind, op).acquire()

        def one(pending) -> int:
            if getattr(self.settings, "_background_delta", False) and shutdown_requested():
                return 0  # Keep its durable links_pass marker for the next cycle.
            item, tgt_id = pending
            kind = _NATIVE_KIND[item["mimeType"]]
            try:
                with _native_slots():
                    n = self._retry(lambda k=kind, t=tgt_id: failpoints.hit("drive.native_links", link_rewrite.rewrite_native(
                        k, self.auth.api("target", k, self.target_user), t,
                        self.db.target_for_source_id, pace=lambda op, k=k: pace(k, op)), user=self.source_user),
                        label=f"{kind}.links")
            except Exception as exc:      # noqa: BLE001 - the file migrated; record, never raise
                self.db.log_audit(self.source_user, item["id"], "link_rewrite",
                                  "FAILED", str(exc)[:200])
                self.db.clear_links_pending(self.source_user, item["id"])
                return 0
            self._after_native_check(item, tgt_id, n)
            self.db.clear_links_pending(self.source_user, item["id"])
            return n

        # Concurrently, as many at once as the user copies files. Live, george's ~800
        # natives were checked one at a time for 16 minutes after the copy ended (2
        # needed a change) -- a third of his Drive pass. The per-API limiters above
        # still hold each app to its own quota (Sheets: 60 reads/min/user), so Docs
        # and Slides no longer queue behind Sheets.
        workers = max(1, min(len(self._pending_native), self.settings.drive_file_workers))
        with futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix=f"links-{self.source_user.split('@')[0]}") as pool:
            fixed = sum(pool.map(one, self._pending_native))
        if fixed:
            log.info("[%s] repointed links inside native copies: %d update(s)",
                     self.source_user, fixed)

    def _links_failed(self, item_id: str) -> bool:
        # A failed rewrite is owed, not final: a 429 left three Sheets on a. -> b. still
        # linking to the source, and nothing ever went back to them.
        prior = self.db.get_audit(self.source_user, item_id, "link_rewrite")
        return prior is not None and str(prior["status"]).startswith("FAILED")

    def _after_native_check(self, item: dict, tgt_id: str, n: int) -> None:
        """Record one native's link check: what was repointed, or a clean result over
        an earlier failure."""
        if n:
            self.db.log_audit(self.source_user, item["id"], "link_rewrite", "SUCCESS",
                              f"{n} link update(s) in the native copy")
            content_written(self.db, self.source_user, item["id"])
            self._restore_modified_time(tgt_id, item, n, late_bump=True)
            self._bump("links_rewritten", n)
            return
        # Nothing to repoint writes nothing -- except over an earlier failure, which
        # would otherwise stand forever. Live: 808 FAILED rows from a run whose APIs
        # were off, every file since checked and found clean.
        prior = self.db.get_audit(self.source_user, item["id"], "link_rewrite")
        if prior is not None and str(prior["status"]).startswith("FAILED"):
            self.db.log_audit(self.source_user, item["id"], "link_rewrite", "SUCCESS",
                              "no Drive links to repoint")

    @staticmethod
    def _cleanup(path: str) -> None:
        try:
            os.remove(path)
        except OSError:
            pass

    # -- delta pass ----------------------------------------------------------
    def _catch_up(self, item: dict, target_id: str, tgt_parent: str, kind: str) -> None:
        """An item copied earlier, brought in step with what the old side changed since: its name and folder, its
        sharing, its description, star, colour, settings and lock, its content and its comments.

        The random test of lessons 229 and 230 plays both sides at once. What somebody did to the copy in the new
        Workspace stays: a copy they deleted is left alone (each change on the old side failed on it, every half hour),
        their edit, name, folder and shares are not written over."""
        keep = keeps(self.settings)
        have = {} if self.settings.dry_run else self._copies().get(target_id)
        if have is None:
            if keep:
                self._bump("skipped")
                return
            have = {}
        lock, moved = have.get("lock") if keep else read_only_lock(item), False
        if not self.settings.dry_run and not str(tgt_parent).startswith("dryrun:"):
            if have.get("lock") and (not lock or self._newer(item, kind)):
                self._unlock(target_id)      # a locked file takes no new title, content or comment
                have = {**have, "lock": None}
            moved = self._delta_rename_move(item, target_id, tgt_parent, kind, have)
            if kind != "shortcut":
                moved = self._delta_shares(item, target_id, have) or moved
            looks = {} if keep else {k: v for k, v in _looks(item).items() if v != have.get(k, _LOOKS[k])}
            # A folder's or shortcut's time. Shared there with somebody who has no account here, it is all that changes: where
            # somebody works in the new account it follows too, each time it moves there, and never goes over theirs (lesson 323).
            seen = kind != "file" and self.db.last_synced_modified_time(self.source_user, item["id"], kind)
            when = item.get("modifiedTime") or ""
            if kind != "file" and when[:19] != (have.get("modifiedTime") or "")[:19] and (not keep or seen and when > seen):
                moved = True
            if moved or looks:
                self._their_edit(item, target_id)
                self._restore_modified_time(target_id, item, 1, also=looks)
                if seen:
                    self.db.source_time_seen(self.source_user, item["id"], kind, when)
        if kind == "file":
            self._maybe_delta_update(item, target_id, str(item.get("mimeType", "")).startswith("application/vnd.google-apps."))
        if lock and not have.get("lock"):
            self._apply_lock(target_id, item, lock)

    def _newer(self, item: dict, kind: str) -> bool:
        """The old side changed it since it was last carried."""
        seen = self.db.last_synced_modified_time(self.source_user, item["id"], kind)
        return not seen or (item.get("modifiedTime") or "") > seen

    def _copies(self) -> dict[str, dict]:
        """{id: what a catch-up compares} for every copy this person has that is not in the bin, in one listing per
        person and run. A person can own half a million files, so a plain one costs an empty dict."""
        with self._copies_lock:
            if self._copies_now is None:
                keep, plain, out, token, seen = keeps(self.settings), {}, {}, None, set()
                while True:
                    r = self._retry(lambda t=token: self.tgt.files().list(
                        pageSize=1000, pageToken=t, **self._where_copies(),
                        fields="nextPageToken,files(id,mimeType,shared,hasAugmentedPermissions,modifiedTime,contentRestrictions,"
                               "shortcutDetails(targetId),"
                               f"inheritedPermissionsDisabled,{','.join(_LOOKS)}{',name,parents' if keep else ''})").execute(),
                        write=False)
                    for f in map(self._as_in_a_drive, r.get("files", [])):
                        row = {k: v for k, v in _looks(f).items() if v != _LOOKS[k]}
                        if f.get("shared"):
                            row["shared"] = True
                        if read_only_lock(f):
                            row["lock"] = read_only_lock(f)
                        if f.get("inheritedPermissionsDisabled"):
                            row["limited"] = True
                        if f.get("mimeType") in (FOLDER_MIME, SHORTCUT_MIME):
                            row["modifiedTime"] = f.get("modifiedTime")
                        if f.get("shortcutDetails"):
                            row["to"] = f["shortcutDetails"].get("targetId")
                        if keep:
                            row["name"], row["parents"] = f.get("name"), f.get("parents") or []
                        out[f["id"]] = row or plain
                    token = next_page_token(r, token, seen, "Drive target copies")
                    if not token:
                        break
                self._copies_now = out
            return self._copies_now

    def _where_copies(self) -> dict:
        return (dict(corpora="drive", driveId=self.target_drive_id, includeItemsFromAllDrives=True,
                     supportsAllDrives=True, q="trashed = false") if self.shared_drive
                else dict(spaces="drive", q="'me' in owners and trashed = false"))

    def _unlock(self, target_id: str) -> None:
        self._retry(lambda: self.tgt.files().update(
            fileId=target_id, body={"contentRestrictions": [{"readOnly": False}]}, fields="id",
            supportsAllDrives=True).execute(), label="drive.files.unlock")

    def _delta_rename_move(self, item: dict, target_id: str, tgt_parent: str, kind: str, have: dict) -> bool:
        """A renamed or moved item is renamed or moved on the target, in place (same id, grants and comments).

        The listing already names every item and its folder, and the ledger kept both at copy time
        (`source_name`, `parent_target_id`), so finding the change costs no request; only a changed item
        writes. Before this a Delta carried content alone: a rename or a move made between the bulk copy and
        the cutover stayed on the source (a. -> b., 8 Dec 2026: 29 of 29 renames and moves missed).
        A mapping with no recorded name or folder (an old ledger) is left alone. True when something was written."""
        row = self.db.conn.execute(
            "SELECT parent_target_id, source_name FROM id_mapping WHERE source_user=? AND source_id=? AND type=?",
            (self.source_user, item["id"], kind)).fetchone()
        if not row:
            return False
        old_parent, old_name = row[0], row[1]
        rename = bool(old_name) and bool(item.get("name")) and item["name"] != old_name
        move = bool(old_parent) and bool(tgt_parent) and old_parent != tgt_parent
        if keeps(self.settings):      # renamed or moved in the new account too: theirs stays
            rename = rename and have.get("name") == old_name
            move = move and old_parent in (have.get("parents") or [])
            move = move and not (kind == "folder" and self._inside(tgt_parent, target_id))
        if move and self._parent_in_use(tgt_parent) != tgt_parent:
            move = False      # never into a folder the person binned
        if not (rename or move):
            return False
        try:
            self._their_edit(item, target_id)
            extra = {}
            if move:
                now = self._retry(lambda: self.tgt.files().get(
                    fileId=target_id, fields="parents", supportsAllDrives=True).execute())
                here = (now or {}).get("parents") or [old_parent]      # a colleague's folder they may not open is not shown to them
                gone = ",".join(p for p in here if p != tgt_parent)
                extra = {"addParents": tgt_parent, **({"removeParents": gone} if gone else {})}
            self._retry(lambda: self.tgt.files().update(
                fileId=target_id, body={"name": item["name"]} if rename else {},
                fields="id", supportsAllDrives=True, **extra).execute(), label="drive.files.move")
        except (PermanentAPIError, RuntimeError) as exc:
            self.db.log_audit(self.source_user, item["id"], kind, "FAILED", f"delta {'rename' if rename else 'move'}: {exc}")
            self._bump("failed")
            return False
        self.db.record_mapping(self.source_user, item["id"], target_id, kind,
                               parent_target_id=tgt_parent, source_name=item["name"])
        if move and have.get("parents"):
            self._copies()[target_id]["parents"] = [tgt_parent]
        self._bump("renamed" if rename else "moved")
        return True      # a rename or a move stamps the target's time with now

    def _inside(self, folder: str | None, top: str) -> bool:
        """`folder` is `top` or lies somewhere in it, in the new account as it is now: both sides moved folders, and
        following the old one would put `top` inside itself. Google refuses that, in every catch-up again."""
        seen = set()
        while folder and folder not in seen:
            if folder == top:
                return True
            seen.add(folder)
            folder = next(iter((self._copies().get(folder) or {}).get("parents") or []), None)
        return False

    def _delta_shares(self, item: dict, target_id: str, have: dict) -> bool:
        """The copy's sharing follows the old file's: added, given another role, taken away. Read only for an item shared
        on either side. a. -> b. P5.7, 12 Dec 2026: 5 files whose last share was removed on a. kept it on b. -- the
        person cut off on the source still opened the copy. True when something was written."""
        if (item.get("capabilities") or {}).get("canEdit") is False:      # an outsider's: who may only look is not told
            return False
        if not item.get("shared") and not have.get("shared"):      # what was given once says nothing of a share made later
            self.db.forget_grants(self.source_user, [row for _role, row in self._given(item["id"]).values()])
            return False
        try:
            return bool(self._follow_shares(item, target_id))
        except QuotaExhausted:
            raise
        except Exception as exc:      # noqa: BLE001 - a share that cannot be carried is logged; the content still goes
            log.warning("[%s] delta share on %s: %s", self.source_user, item.get("name"), exc)
            return True

    def _given(self, sid: str) -> dict[str, tuple[str, str]]:
        """{whom, as in the record's key: (the role Bitport gave them on this item, or MADE_THERE; that key)}"""
        return {r["item_id"].lower(): (r["error_message"].removeprefix("role="), r["item_id"]) for r in self.db.conn.execute(
            "SELECT item_id, error_message FROM audit_log WHERE source_user=? AND item_type='acl' AND status='SUCCESS' AND "
            "item_id >= ? AND item_id < ? AND (error_message LIKE 'role=%' OR error_message=?)",
            (self.source_user, f"{sid}:", f"{sid};", MADE_THERE))}

    def _follow_shares(self, item: dict, target_id: str) -> int:
        """Bitport changes and takes away only what it gave itself (its own record of the grant, with the role the copy
        still has): what somebody in the new Workspace shared, changed or stopped sharing is theirs. Until lesson 229 a
        colleague's grant the old side did not have went whoever had made it -- a share made in the new account was gone
        within half an hour -- while an outsider's or a link's stayed for good after the old side had ended it."""
        sid = item["id"]
        read = lambda svc, fid, **kw: every_permission(lambda t: self._retry(lambda: svc.permissions().list(
            fileId=fid, fields=PERM_FIELDS, supportsAllDrives=True, pageToken=t).execute(),
            label="drive.permissions.list", write=False, **kw))
        source = read(self.src, sid, tenant="source")
        wanted = {_grantee(b): (b, key) for b, key in self._translate_grants(sid, source)}
        held, there = {}, {}
        for p in read(self.tgt, target_id):
            there[_grantee(p)] = p
            if p.get("role") != "owner" and (role := _own_role(p)):
                held[_grantee(p)] = {**p, "role": role}
        given, keep, new, writes = self._given(sid), keeps(self.settings), [], 0
        gave = lambda p: given.get(_share_key(sid, p).lower(), (None, None))
        for who, (body, key) in wanted.items():
            now = held.get(who)
            if now is None:
                # Given before and gone now: removed by the person who uses it (lesson 210). Outside a shared drive Google
                # folds a share into the folder's when that gives as much: there only a better one is something to give.
                if not (keep and gave(body)[0]) and (self.shared_drive or not _covers(there.get(who), body)):
                    new.append((body, key))
            elif (now.get("role") != body["role"] or not keep and _until(now) != _until(body)) and gave(body)[0] in (
                    (now.get("role"),) if keep else (now.get("role"), None)):
                self._their_edit(item, target_id)
                if put_share(self.tgt, lambda fn: self._retry(fn, label="drive.permissions.update"), target_id, body, now):
                    self.db.log_audit(self.source_user, key, "acl", "SUCCESS", f"role={body['role']}")
                    writes += 1
            elif keep and not gave(body)[0]:
                self.db.log_audit(self.source_user, key, "acl", "SUCCESS", MADE_THERE)
        ended = [(who, p) for who, p in held.items() if who not in wanted and gave(p)[0] == p.get("role")]
        # What they still have on the old side, by its folders: their own share here goes where it gives more than that.
        reach = {_grantee(b): b for b, _k in self._translate_grants(
            sid, [{k: v for k, v in p.items() if k != "permissionDetails"} for p in source])} if ended else {}
        for who, p in ended:
            if not _covers(reach.get(who), p) and ended_there(self.auth, self.db, self.settings, who[1]):
                role, row = gave(p)
                self._their_edit(item, target_id)
                self._retry(lambda pid=p["id"]: self.tgt.permissions().delete(
                    fileId=target_id, permissionId=pid, supportsAllDrives=True).execute(), label="drive.permissions.delete")
                self.db.log_audit(self.source_user, row, "acl", "REMOVED_ON_SOURCE",
                                  f"role={role}: the source no longer shares it")
                self._bump("shares_removed")
                writes += 1
        # The old side has it no more (one that stays here is theirs alone by now), or the folder gives as much and Google
        # folded it into the folder's: what the old side shares later, or what is left once the folder's share ends, is given anew.
        live = {_share_key(sid, p).lower() for p in (
            *(p for who, p in held.items() if who in wanted or gave(p)[0] == p.get("role")),
            *(b for who, (b, _k) in wanted.items() if self.shared_drive or not _covers(there.get(who), b)))}
        self.db.forget_grants(self.source_user, [row for who, (_role, row) in given.items() if who not in live])
        if new:
            self._their_edit(item, target_id)
            writes += self._create_permissions_batched(target_id, new)
        return writes

    def _maybe_delta_update(self, item: dict, target_id: str, is_native: bool) -> None:
        last_synced = self.db.last_synced_modified_time(self.source_user, item["id"], "file")
        src_mtime = item.get("modifiedTime") or ""
        if last_synced and src_mtime <= last_synced:
            self._bump("skipped")
            return
        row = self.db.get_audit(self.source_user, item["id"], "file")
        if not last_synced and row and row["status"] == "SUCCESS" and src_mtime[:19] < row["timestamp"][:19]:
            # Made new through Google's API (a Form), and its time went unrecorded until lesson 233: every catch-up took it
            # for edited and said so. It has not changed since it was migrated.
            if not self.settings.dry_run:
                self.db.source_time_seen(self.source_user, item["id"], "file", src_mtime)
                settled(self.db, self.source_user, item["id"])
            self._bump("skipped")
            return

        if self.settings.dry_run:
            log.info("[DRY RUN] would update changed file %s", item["name"])
            self._bump("files")
            return
        theirs = self._their_edit(item, target_id)
        if self._content_unchanged(item, target_id, is_native, last_synced, theirs):
            # A share, a rename, a move or a comment moves the source's modifiedTime too. Re-sending the bytes for it added
            # a revision, and for a Doc a .docx round trip that changed how it renders (a. -> b., 8 Dec 2026: judy's
            # shared PDF, Docs only renamed by the tests). Only the time and the new comments are carried.
            self._restore_modified_time(target_id, item, 1, late_bump=bool(self._new_comments(item, target_id)))
            self.db.source_time_seen(self.source_user, item["id"], "file", item.get("modifiedTime"))
            self._bump("skipped")
            return
        if theirs:
            # Edited on both sides since the last sync: the edit made in the new Workspace stays, and the old account's
            # newer version is named for a person (lesson 210).
            self.db.log_audit(self.source_user, item["id"], "file_edited_twice", "KEPT_NEW_EDIT",
                              _named(item, "edited in the old account and in the new one; the new one's version was kept"))
            n = self._new_comments(item, target_id)
            self._restore_modified_time(target_id, item, n, late_bump=bool(n))
            self._bump("skipped")
            return
        if self._replace_content(item, target_id, is_native):
            n = self._new_comments(item, target_id)
            self._restore_modified_time(target_id, item, n, late_bump=bool(n))

    def _new_comments(self, item: dict, target_id: str) -> int:
        """Comments and replies added since the copy: a catch-up brought none, and only a check that happened to read the
        file found them missing (lesson 230)."""
        return self._sync_comments(item["id"], target_id, standing=True) if (
            self.settings.migrate_comments and item.get("mimeType") != FORM_MIME) else 0

    def _their_edit(self, item: dict, target_id: str) -> str | None:
        """The time of a copy somebody edited in the new Workspace after Bitport's last write to its content; None when
        nobody did. Asked before a catch-up's first write to the copy: that write moves the copy's time, and this is the
        one put back. Not of a Form: a catch-up never writes its content, and the form editor's own writes are not recorded."""
        if "_theirs" not in item:
            item["_theirs"] = None if item.get("mimeType") in (FOLDER_MIME, SHORTCUT_MIME, FORM_MIME) else copy_edited(
                self.db, self.tgt, self._retry, self.source_user, item["id"], target_id, by_time=keeps(self.settings))
        return item["_theirs"]

    def _parent_in_use(self, tgt_parent: str) -> str:
        """Where something new goes: its folder, or the top of the Drive when somebody binned or deleted that folder --
        inside it, Google would delete the new item with it after 30 days (lesson 210). What lay in a closed folder goes into
        a closed one there."""
        if not (self.delta and keeps(self.settings)) or self.settings.dry_run or not self._gone(tgt_parent):
            return tgt_parent
        return self._closed_folder(self._tgt_root) if tgt_parent in self._closed else self._tgt_root

    def _gone(self, folder: str) -> bool:
        """Somebody binned or deleted this folder in the new Workspace. Asked once a run."""
        cache = self.__dict__.setdefault("_folder_gone", {})
        if folder not in cache:
            try:
                cache[folder] = bool((self._retry(lambda: self.tgt.files().get(
                    fileId=folder, fields="trashed", supportsAllDrives=True).execute()) or {}).get("trashed"))
            except (PermanentAPIError, RuntimeError) as exc:
                cache[folder] = status_of(exc) == 404
        return cache[folder]

    def _content_unchanged(self, item: dict, target_id: str, is_native: bool, last_synced: str | None,
                           theirs: str | None = None) -> bool:
        """True only on evidence: equal MD5 with the target copy, or (a native file, or a copy edited in the new
        Workspace) no source revision newer than the last sync. Anything unreadable is a change, as before."""
        try:
            if not is_native and not theirs:
                md5 = item.get("md5Checksum")
                got = self._retry(lambda: self.tgt.files().get(
                    fileId=target_id, fields="md5Checksum", supportsAllDrives=True).execute())
                return bool(md5) and (got or {}).get("md5Checksum") == md5
            if not last_synced:
                return False
            latest = max((t for t, _ in versions(self.src, item["id"], self._retry, tenant="source")), default="")
            return bool(latest) and latest <= last_synced
        except Exception:      # noqa: BLE001 - unknown is a change: sending the content is the safe side
            return False

    def _replace_content(self, item: dict, target_id: str, is_native: bool) -> bool:
        """New content for the SAME target file: the delta's update, and the mirror's.

        Streams the bytes -- files.copy cannot overwrite an existing file, so an edit
        never takes the server-side path. A native file is exported and re-imported
        into the existing Doc/Sheet/Slide, which Drive converts; what that round trip
        loses and the API can write back is put back (native_styles, as a first copy does). False when nothing was
        written (no export format, or a read or write that failed and was recorded).
        """
        if _NATIVE_KIND.get(item.get("mimeType")) == "sheets" and self._collects_answers(item, target_id):
            return self._carry_into_linked_sheet(item, target_id)
        if is_native:
            export_mime, _ext = EXPORT_MIME_MAP.get(item["mimeType"], (None, None))
            if not export_mime or export_mime.startswith("image/"):      # a Form; a drawing leaves as a picture only
                # Skipped without a word until lesson 230. The copy still shows what was migrated, so it keeps that time.
                self.db.log_audit(self.source_user, item["id"], "file_edited_twice", "KEPT_NEW_EDIT",
                                  _named(item, "edited in the old Workspace after it was migrated, and Google offers no way to "
                                               "bring that into the new one. Make the same change there by hand"))
                self._bump("skipped")
                return False
            try:
                path, size = self._download_via(
                    lambda: self.src.files().export_media(fileId=item["id"], mimeType=export_mime)
                )
            except (PermanentAPIError, RuntimeError) as exc:
                self.db.log_audit(self.source_user, item["id"], "file", "FAILED", str(exc))
                self._bump("failed")
                return False
            mimetype_for_upload = export_mime
        else:
            size = int(item.get("size") or 0)
            self.quota.reserve(size)
            try:
                path, size = self._download_flagged_too(item)
            except (PermanentAPIError, RuntimeError) as exc:
                self.quota.refund(size)
                self.db.log_audit(self.source_user, item["id"], "file", "FAILED", str(exc))
                self._bump("failed")
                return False
            mimetype_for_upload = item.get("mimeType")

        body = {"modifiedTime": item.get("modifiedTime")}
        try:
            media = MediaFileUpload(path, mimetype=mimetype_for_upload,
                                    resumable=size > LARGE_UPLOAD_THRESHOLD)
            done = self._retry(lambda: self.tgt.files().update(
                fileId=target_id, body=body, media_body=media,
                fields="id,md5Checksum,modifiedTime", supportsAllDrives=True,
            ).execute())
        except (PermanentAPIError, RuntimeError) as exc:
            if not is_native:
                self.quota.refund(size)
            self.db.log_audit(self.source_user, item["id"], "file", "FAILED", str(exc))
            self._bump("failed")
            return False
        finally:
            self._cleanup(path)
        # The round trip drops each paragraph's spacingMode (and a Sheet's grid and time zone): a Delta's re-import of
        # 4 edited Docs on a. -> b. left them 0.5 pt tighter per line, the only differences between 296 and 300 users at
        # parity (13 Dec 2026). Put back as on a first copy; its write moves the modifiedTime, restored below.
        restyled = is_native and item.get("mimeType") in _NATIVE_KIND and self._after_round_trip(item, target_id)
        # A re-import of exported bytes into a native file ignores the modifiedTime asked for in the same call,
        # as a native create does (_sync_native): dharan's delta left two edited Sheets at their update time
        # (25 Nov 2026). The reply says what Drive kept, so a restore runs only when it disagrees.
        kept, want = (done or {}).get("modifiedTime"), item.get("modifiedTime")
        if want and kept and (restyled or kept[:19] != want[:19]):
            # A restyle is a Sheets/Docs batchUpdate, and Google moves the file's time again minutes after one, over a
            # restore made at once (infinexcreation.com's Sheet after the 10:06 am catch-up, lesson 149): watched.
            self._restore_modified_time(target_id, item, 1, late_bump=restyled)
        return self._content_replaced(item, target_id, is_native, size)

    def _collects_answers(self, item: dict, target_id: str) -> bool:
        """A relinked Form's answers land in this copied Sheet (form_relink)."""
        from form_relink import linked_forms
        try:
            return bool(self._retry(lambda: linked_forms(self.auth, self.db, item["id"], target_id), label="forms.get",
                                    write=False))
        except (PermanentAPIError, RuntimeError) as exc:
            log.warning("[%s] could not ask whether a Form writes to %s; it is written in place: %s", self.source_user,
                        item.get("name"), exc)
            return True

    def _carry_into_linked_sheet(self, item: dict, target_id: str) -> bool:
        """An edit of a Sheet whose copy collects its relinked Form's answers: an old Form that is still answered makes one
        with every answer. Written in place, never imported over the copy (native_repair.carry_into_linked_sheet)."""
        import native_repair
        try:
            self._retry(lambda: native_repair.carry_into_linked_sheet(
                self.auth.api("source", "sheets", self.reader or self.source_user),
                self.auth.api("target", "sheets", self.target_user),
                item["id"], target_id, self.db.target_for_source_id,
                pace=_native_project_limiter("sheets", "read").acquire), label="sheets.linked")
        except (PermanentAPIError, RuntimeError) as exc:
            self.db.log_audit(self.source_user, item["id"], "file", "FAILED", str(exc))
            self._bump("failed")
            return False
        self._restore_modified_time(target_id, item, 1, late_bump=True)
        return self._content_replaced(item, target_id, True, 0)

    def _content_replaced(self, item: dict, target_id: str, is_native: bool, size: int) -> bool:
        self.db.log_audit(self.source_user, item["id"], "file", "SUCCESS",
                          modified_time=item.get("modifiedTime"), bytes_moved=size)
        content_written(self.db, self.source_user, item["id"], old_side=True)
        self._bump("files")
        if is_native and self.settings.rewrite_drive_links and item.get("mimeType") in _NATIVE_KIND:
            # The export names the SOURCE's files: live, every mirrored edit of a Doc
            # with links pointed it back at the source. Repointed in place at the end.
            self._pending_native.append((item, target_id))
            self.db.mark_links_pending(self.source_user, item["id"])
        return True

    # -- shortcuts (two-pass) ---------------------------------------------------
    def _defer_shortcut(self, item: dict, tgt_parent: str) -> None:
        # Checked here, not just in the fixup pass: a shortcut already mapped
        # from a previous run must never be re-queued, or a resumed run
        # duplicates every shortcut it had already migrated.
        existing = self.db.get_target_id(self.source_user, item["id"], "shortcut")
        if existing and not self._opens_an_outdated_copy(item, existing):
            if self.delta:
                self._catch_up(item, existing, tgt_parent, "shortcut")
            self._bump("skipped")
            return
        self._pending_shortcuts.append((item, tgt_parent))

    def _opens_an_outdated_copy(self, item: dict, shortcut: str) -> bool:
        """It was made when its file was not handed to a colleague yet, whose copy is the current one now (lesson 295)."""
        copies = {r["target_id"]: r["outdated"] for r in self.db.copies_of(
            (item.get("shortcutDetails") or {}).get("targetId") or "", ("file", "folder"))}
        return (self.delta and not self.settings.dry_run and any(copies.values()) and not all(copies.values())
                and bool(copies.get((self._copies().get(shortcut) or {}).get("to"))))

    def _fixup_shortcuts(self) -> None:
        for item, tgt_parent in self._pending_shortcuts:
            if getattr(self.settings, "_background_delta", False) and shutdown_requested():
                return
            target_id = (item.get("shortcutDetails") or {}).get("targetId")
            # This user's own copy first; else whoever's copy exists. A shortcut usually
            # points at a colleague's file -- live, dharan: ward7 and info@ each had one
            # left SKIPPED_UNRESOLVED_TARGET although planning@'s copy was on the target.
            # Every copy is a candidate, in that order: a colleague's copy this user cannot see
            # answers 404 (account 3, ward1@, 2026-11-02, which FAILED the user on one shortcut),
            # and another copy may well be reachable. Not one that is outdated by now (lesson 295).
            candidates = [r["target_id"] for r in sorted(self.db.copies_of(target_id, ("file", "folder")),
                                                         key=lambda r: r["source_user"] != self.source_user) if not r["outdated"]]
            if not candidates:
                self.db.log_audit(self.source_user, item["id"], "shortcut",
                                  "SKIPPED_UNRESOLVED_TARGET",
                                  "shortcut target has not migrated")
                self._bump("skipped")
                continue

            if self.settings.dry_run:
                log.info("[DRY RUN] would create shortcut %s", item["name"])
                self._bump("files")
                continue

            tgt_parent = self._parent_in_use(tgt_parent)
            # Its own times too: live, seeduser200's shortcut was the one Drive item
            # whose created/modified time was the copy's. Dropped if Drive refuses them.
            times = {k: item[k] for k in ("createdTime", "modifiedTime", "starred", "description") if item.get(k)}
            result, last_exc, unreachable = None, None, 0
            for mapped in candidates:
                body = {"name": item["name"], "mimeType": SHORTCUT_MIME,
                        "parents": [tgt_parent], "shortcutDetails": {"targetId": mapped}}
                try:
                    try:
                        result = self._retry(lambda: self.tgt.files().create(
                            body={**body, **times}, fields="id", supportsAllDrives=True,
                        ).execute())
                    except (PermanentAPIError, RuntimeError):
                        if not times:
                            raise
                        result = self._retry(lambda: self.tgt.files().create(
                            body=body, fields="id", supportsAllDrives=True,
                        ).execute())
                    break
                except (PermanentAPIError, RuntimeError) as exc:
                    last_exc = exc
                    if status_of(exc) == 404 or "not found" in str(exc).lower():
                        unreachable += 1
                        continue        # this copy is not visible to this user; try the next
                    break               # any other refusal is a real failure
            if result is None:
                if last_exc is not None and unreachable == len(candidates):
                    # Every copy is out of this user's reach for now (not shared with them yet).
                    # A reasoned skip, re-walked by repair once another copy lands, not a failure.
                    self.db.log_audit(self.source_user, item["id"], "shortcut",
                                      "SKIPPED_UNRESOLVED_TARGET",
                                      f"no copy of the shortcut's target is reachable by this user "
                                      f"({len(candidates)} tried): {str(last_exc)[:160]}")
                    self._bump("skipped")
                else:
                    self.db.log_audit(self.source_user, item["id"], "shortcut", "FAILED", str(last_exc))
                    self._bump("failed")
                continue

            first = self.db.copies_of(item["id"], ("shortcut",))
            self.db.record_mapping(self.source_user, item["id"], result["id"], "shortcut",
                                   parent_target_id=tgt_parent, source_name=item["name"])
            self.db.log_audit(self.source_user, item["id"], "shortcut", "SUCCESS")
            self._bump("files")
            self._bin_the_first(item["id"], first)

    def _bin_the_first(self, sid: str, first: list) -> None:
        """Nothing of a shortcut can be changed. So one handed over in the old Workspace was made anew for its new owner just
        now, and one that opened an outdated copy for its own; the first one goes into the bin, unless they put it elsewhere
        since (lesson 295)."""
        for r in first:
            mine, tid = r["source_user"] == self.source_user, r["target_id"]
            them = self.target_user if mine else self.db.resolve_identity(r["source_user"]) or r["source_user"]
            try:
                if not mine and (self.shared_drive or not self._seen("source", self.source_user, sid).get("ownedByMe")):
                    continue      # an outsider's: each has their own
                there = self._seen("target", them, tid)
                if there.get("parents") and r["parent_target_id"] not in there["parents"]:
                    continue
                if there and not there.get("trashed"):
                    self._retry(lambda: self.auth.target_drive(them).files().update(
                        fileId=tid, body={"trashed": True}, fields="id", supportsAllDrives=True).execute())
            except QuotaExhausted:
                raise
            except Exception as exc:      # noqa: BLE001 - nobody can ask as them, say: both stay
                log.warning("[%s] the first copy of a shortcut, %s's, stays: %s", self.source_user, them, exc)
                continue
            if not mine:
                self.db.forget_mapping(r["source_user"], sid, "shortcut")
                for kind in ("shortcut", "placement"):
                    self.db.forget_grants(r["source_user"], [sid], kind)

    # -- comments ---------------------------------------------------------------
    def _sync_comments(self, source_id: str, target_id: str, **kw) -> int:
        """
        Copy a file's comment threads. Returns how many writes landed, because
        each one bumps modifiedTime and the caller has to undo that afterwards.
        `standing=True`: a copy people can already open (migration_comments.reconcile).

        The unavoidable caveat: the Drive API has no way to write a comment
        *as* another person, so every migrated comment is authored by the
        impersonated target user. The original author and timestamp are
        preserved by prefixing them into the comment text, which is ugly but
        honest -- silently reattributing a colleague's comment to whoever ran
        the migration is worse.
        """
        if self.settings.dry_run:
            return 0
        from migration_comments import reconcile
        try:
            written=reconcile(self,source_id,target_id,**kw)
            self._bump("comments",written)
            return written
        except Exception as exc:
            if status_of(exc) == 404 and self._has_no_comments_api(source_id):
                # Apps Script projects and Forms have no Drive comments: the API answers 404 for
                # them. A failure that can never succeed recurred on every run (since 3 Nov 2026,
                # oversight's watch_recurring, incident #41) -- it is a fact about the type.
                self.db.log_audit(self.source_user, source_id, "comment", "SKIPPED_NO_COMMENTS_API",
                                  "this file type has no Drive comments")
                return 0
            from migration_comments import UNREADABLE_BY_GOOGLE, not_its_type
            if status_of(exc) == 500 and not_its_type(self.src, source_id):
                self.db.log_audit(self.source_user, source_id, "comment", UNREADABLE_BY_GOOGLE,
                                  "Google cannot read this file's comments: its bytes are not the type it claims")
                return 0
            self.db.log_audit(self.source_user,source_id,"comment","FAILED",str(exc))
            log.warning("[%s] comment thread remains unresolved on %s: %s",self.source_user,source_id,exc)
            # A transport failure can hide a write that landed (a reply lost after the comment was created): count
            # it, so the modifiedTime restore and the late re-stamp check still run. F-lost, 28 Nov 2026: a PDF kept
            # the run's time. A refusal raised before any write (a precondition) is not one.
            from googleapiclient.errors import HttpError
            landed = isinstance(exc, (OSError, TimeoutError)) or (
                isinstance(exc, HttpError) and getattr(exc.resp, "status", 0) >= 500)
            return getattr(exc, "written", 0) or (1 if landed else 0)

    NO_COMMENTS_API = ("application/vnd.google-apps.script", "application/vnd.google-apps.form",
                       "application/vnd.google-apps.site", "application/vnd.google-apps.map",
                       "application/vnd.google-apps.jam", "application/vnd.google-apps.folder",
                       "application/vnd.google-apps.shortcut")

    def _has_no_comments_api(self, source_id: str) -> bool:
        try:
            mime = self._retry(lambda: self.src.files().get(
                fileId=source_id, fields="mimeType", supportsAllDrives=True).execute(),
                write=False, tenant="source").get("mimeType")
        except Exception:      # noqa: BLE001 - unknown: keep it a failure
            return False
        return mime in self.NO_COMMENTS_API

    # -- ACL translation -----------------------------------------------------------
    def _sync_acls(self, source_id: str, target_id: str,
                   shared: bool | None = None, resume: bool = False,
                   only: set[str] | None = None) -> int:
        """
        Returns the number of grants actually applied -- the caller needs that
        to know whether modifiedTime has to be re-asserted.

        `shared` comes from the file listing and lets the whole call be
        skipped. A file Drive reports as unshared carries no permission but
        the owner's, and the loop below skips owner rows, so listing them can
        only ever return nothing to do.

        Worth one round trip per unshared file, not two: the modifiedTime
        restore already short-circuits on zero writes applied, so an unshared
        file never paid for it either way. Measured on a live tenant, 372 of
        504 files were unshared -- about 19% of that corpus's Drive calls.

        Only an explicit False skips. `None` means the caller did not ask for
        the field, and guessing there would trade a round trip for silently
        dropped ACLs. In a shared drive it is Google's hasAugmentedPermissions
        (_as_in_a_drive): "whether there are permissions directly on this file".
        """
        # A MOVED file (same id on both sides) carries its own sharing across, and only
        # the target can still read it -- the source no longer holds it.
        moved = source_id == target_id
        if shared is False and not moved:
            return 0
        try:
            perms = every_permission(lambda t: self._retry(lambda: (self.tgt if moved else self.src).permissions().list(
                fileId=source_id, fields=PERM_FIELDS, supportsAllDrives=True, pageToken=t,
            ).execute(), label="drive.permissions.list", write=False, tenant="source"))
        except (PermanentAPIError, RuntimeError) as exc:
            # Record it, do not merely warn. A warning scrolls past and leaves
            # nothing for `report` or resolve_failures to act on, so a file
            # whose sharing never transferred looked identical to one with no
            # sharing at all.
            #
            # But "denied" is not "failed". A user who is merely a *reader*
            # on someone else's file cannot enumerate its permissions --
            # Google returns 403 insufficientFilePermissions, and that is
            # correct behaviour, not an error. It happens on every
            # externally-owned shared-with-me file, which MIGRATE_EXTERNAL_
            # SHARES copies precisely because nobody inside the org owns
            # them. B6 logged 18 of these against a run that was otherwise
            # perfect, and a clean migration that reports 18 failures is how
            # operators learn to ignore the failure count -- the same
            # desensitising this project has already been bitten by.
            #
            # There is genuinely nothing to preserve: grants that cannot be
            # read cannot be recreated, and the file itself copied fine.
            denied = "insufficientFilePermissions" in str(exc)
            status = "SKIPPED_NO_PERMISSION" if denied else "FAILED"
            log.log(logging.INFO if denied else logging.WARNING,
                    "[%s] could not list permissions on %s: %s",
                    self.source_user, source_id, exc)
            self.db.log_audit(self.source_user, f"{source_id}:(list-failed)",
                              "acl", status,
                              f"could not read source permissions: {exc}")
            if not denied:
                self._bump("acl_failed")
            return 0

        listed = f"{source_id}:(list-failed)"
        if only is None and (self.db.get_audit(self.source_user, listed, "acl") or {"status": ""})["status"] == "FAILED":
            self.db.log_audit(self.source_user, listed, "acl", "SUCCESS", "read on a later try")
        grants = self._translate_grants(source_id, perms, resume=resume)
        if only is not None:          # repair: just the grants it was asked to put back
            grants = [g for g in grants if g[1] in only]
        if not moved:
            return self._create_permissions_batched(target_id, grants)
        # What it already carries came with it -- an outsider, a link share -- and only
        # the source accounts' grants become their target accounts'.
        have = {_grant_key(p) for p in perms}
        applied = self._create_permissions_batched(
            target_id, [g for g in grants if _grant_key(g[0]) not in have])
        self._drop_replaced_source_grants(target_id)
        return applied

    def _drop_replaced_source_grants(self, fid: str) -> None:
        """A moved file keeps its direct grants, the source accounts' among them -- now
        accounts outside the file's organisation. Each one whose person holds a grant
        through their target account is removed; one whose person has no target account
        yet keeps it (an owed grant), so nobody loses a file before they arrive."""
        src_dom = (self.settings.source_domain or "").lower()
        tgt_dom = (self.settings.target_domain or "").lower()
        try:
            perms = every_permission(lambda t: self._retry(lambda: self.tgt.permissions().list(
                fileId=fid, supportsAllDrives=True, pageToken=t,
                fields="nextPageToken,permissions(id,type,role,emailAddress,domain)").execute(), write=False))
        except (PermanentAPIError, RuntimeError) as exc:
            log.warning("[%s] could not re-read %s's sharing to drop source access: %s",
                        self.source_user, fid, exc)
            return
        holders = {p["emailAddress"].lower() for p in perms if p.get("emailAddress")}
        domains = {(p.get("domain") or "").lower() for p in perms if p.get("type") == "domain"}
        for p in perms:
            who = (p.get("emailAddress") or p.get("domain") or "").lower()
            if p.get("role") == "owner" or not src_dom:
                continue
            if p.get("type") in ("user", "group") and who.endswith("@" + src_dom):
                mapped = (self.db.resolve_identity(who) or "").lower()
                if not mapped or mapped not in holders:
                    continue
            elif not (p.get("type") == "domain" and who == src_dom and tgt_dom in domains):
                continue
            try:
                self._retry(lambda: self.tgt.permissions().delete(
                    fileId=fid, permissionId=p["id"], supportsAllDrives=True).execute())
            except (PermanentAPIError, RuntimeError) as exc:
                log.warning("[%s] could not drop %s's source access to %s: %s",
                            self.source_user, who, fid, exc)
                continue
            self.db.log_audit(self.source_user, f"{fid}:{who}", "acl", SOURCE_GRANT_REPLACED,
                              f"{p.get('role')} for {who} dropped: the target account holds it")

    def _own_shares(self, source_id: str, perms: list[dict]) -> list[dict]:
        """Those of an item's shares that its copy is given itself, each with the role it gets there.

        An item gets what it was shared with itself: whom its folder or its shared drive lets in, the copied folder and
        drive let in too. Given to each file as well, Google folds it into the folder's (60 of 60 files of a client, read
        31 Dec 2026), and in a shared drive it outlived the membership: who had left went on opening every file (lesson
        249). Only a copy that lies outside its folder needs the folder's shares as its own: one that waits at the top of
        its owner's Drive for a colleague's folder (_place_later), and what an outsider shared."""
        perms = shares_since(perms, self.source_user, self.settings.source_domain)
        in_drive = bool(self.shared_drive) or any(d.get("inheritedFrom") for p in perms for d in p.get("permissionDetails") or [])
        placed = self.db.get_audit(self.source_user, source_id, "placement")
        stays = placed is not None and placed["status"] == "SKIPPED_PARENT_READ_ONLY"      # its folder has a shortcut to it
        keep_inherited = (not in_drive and (stays or _inherited_grants(perms) <= STRAY_GRANTS_LIMIT)
                          and (placed is not None and placed["status"] != "SUCCESS"
                               or not self._owned_by_source_org({"owners": [p for p in perms if p.get("role") == "owner"]})))
        out = []
        for p in perms:
            if p.get("role") == "owner":
                continue
            details = p.get("permissionDetails") or []
            # Skipped only when ALL of it is inherited. A grantee can hold a
            # direct grant on the file on top of an inherited one (commenter on
            # the file, reader through its folder) and Drive lists that as ONE
            # permission with both details; skipping it for having an inherited
            # part dropped the direct grant -- the one-to-one check found one
            # such file in nearly every user's sample, reader on the target
            # where the source had commenter.
            direct = [d for d in details if not d.get("inherited")]
            if details and not direct and not keep_inherited:
                continue

            # The folder carries the inherited part; the file gets its own.
            role = p["role"] if keep_inherited else _own_role(p) or p["role"]
            # organizer/fileOrganizer exist only in a shared drive. They show up in a file's list because its membership
            # reaches everything inside, and Drive refuses them on a file outside one (403
            # organizerOnNonTeamDriveNotSupported: 29 failures no retry could fix on the first shared-drive run).
            # shared_drives._sync_members carries the membership itself; a folder in there can be given one directly.
            if role in ("organizer", "fileOrganizer") and not (in_drive and direct):
                continue
            out.append({**p, "role": role})
        return out

    def _translate_grants(self, source_id: str, perms: list[dict],
                          resume: bool = False) -> list[tuple[dict, str | None]]:
        """The target grants a source file's permissions become, with each one's audit
        key. Shared with the mirror's sharing diff (mirror.py), so a migrated file and a
        mirrored one can never translate the same source sharing differently."""
        batch: list[tuple[dict, str | None]] = []
        for p in self._own_shares(source_id, perms):
            body: dict = {"type": p["type"], "role": p["role"]}

            if p["type"] in ("user", "group"):
                email = p.get("emailAddress")
                if not email:
                    # A grantee with no resolvable email at all -- typically
                    # a dangling permission left behind after the grantee's
                    # account was deleted. Nothing to translate or preserve;
                    # attempting to send an empty emailAddress to the API
                    # just produces a confusing 400.
                    self.db.log_audit(self.source_user, f"{source_id}:(no-email)",
                                      "acl", "SKIPPED_UNMAPPED_IDENTITY",
                                      "permission has no emailAddress (likely an "
                                      "orphaned grant from a deleted account)")
                    continue
                mapped = (self.db.resolve_identity(email)
                          or (self.db.target_for_source_id(email.lower(), ("group",))
                              if p["type"] == "group" else None))
                if mapped:
                    body["emailAddress"] = mapped
                elif email.split("@")[-1].lower() == self.settings.source_domain.lower():
                    self.db.log_audit(self.source_user, f"{source_id}:{email}", "acl",
                                      "SKIPPED_UNMAPPED_IDENTITY",
                                      f"no identity_map entry for {email}")
                    continue
                else:
                    body["emailAddress"] = email
            elif p["type"] == "domain":
                domain = p.get("domain")
                if domain and domain.lower() == self.settings.source_domain.lower():
                    domain = self.settings.target_domain
                body["domain"] = domain
                body["allowFileDiscovery"] = p.get("allowFileDiscovery", False)
            elif p["type"] == "anyone":
                body["allowFileDiscovery"] = p.get("allowFileDiscovery", False)
            else:
                continue
            audit_key = _share_key(source_id, body)

            # A share set to expire has to stay set to expire. Dropping the
            # field silently converted every timed external share into a
            # permanent one -- the migration quietly granting more access
            # than the source ever did. Drive only accepts an expiry on user
            # and group grants, so the other types keep none by definition.
            expires = p.get("expirationTime")
            if expires and p["type"] in ("user", "group"):
                if _expiry_is_settable(expires):
                    body["expirationTime"] = expires
                else:
                    log.warning(
                        "[%s] %s: cannot carry the %s expiry on the grant to %s "
                        "(outside Drive's now..+1y window); it lands permanent",
                        self.source_user, source_id, expires,
                        body.get("emailAddress", "?"))

            if resume and audit_key:
                # Finishing an interrupted item: a grant already created, or already
                # decided against, is not attempted again -- attempting the ones that
                # cannot land (a grantee with no account) is what makes sharing slow.
                prior = self.db.get_audit(self.source_user, audit_key, "acl")
                if prior is not None and (prior["status"] == "SUCCESS" or str(prior["status"]).startswith("SKIPPED")):
                    continue
            batch.append((body, audit_key))
        return batch

    def _create_permissions_batched(self, target_id: str,
                                    grants: list[tuple[dict, str]]) -> int:
        """
        Create grants on the target, batching them into as few HTTP round
        trips as possible.

        The hot path costs a round trip per permissions.create call (p50
        ~550ms measured on the live tenant), and a shared file commonly has
        several grantees. The real client exposes BatchHttpRequest, which
        folds up to `acl_batch_size` creates into one request. Failures are
        attributed per-grant so the audit trail stays one row per failed
        grant, exactly as the loop it replaces produced.

        Returns the number of grants actually applied, so the caller knows
        whether modifiedTime has to be re-asserted.
        """
        grants = [g for g in grants if not self._owed_to_missing_account(*g)]
        if not grants:
            return 0

        batch_size = (1 if getattr(self.settings,"first_pass_acceptance",False) else
                      max(int(getattr(self.settings, "acl_batch_size", 1) or 1), 1))
        applied = 0
        for start in range(0, len(grants), batch_size):
            chunk = grants[start:start + batch_size]
            applied += self._create_permissions_chunk(target_id, chunk)
        return applied

    def _owed_to_missing_account(self, body: dict, audit_key: str | None) -> bool:
        """A share with a colleague who has no account on the target yet: recorded as
        owed at once, without the ~40 s window meant for an account this run just
        created. Live, 63 such grants (colleagues not in a 2-user batch) cut a run to
        0.5 calls/s. repair.reapply_owed_grants grants it once the account exists."""
        email = body.get("emailAddress") or ""
        if (body.get("type") != "user" or not audit_key
                or not _in_target_domain(email, self.settings)
                or _target_account_exists(self.auth, email) is not False):
            return False
        self.db.log_audit(self.source_user, audit_key, "acl", OWED_GRANT,
                          f"{email} has no account on the target yet; "
                          "repair grants it once it does")
        return True

    def _create_permissions_chunk(self, target_id: str,
                                  chunk: list[tuple[dict, str]]) -> int:
        """One batch's worth of grants: either a single BatchHttpRequest round
        trip (real client) or N create calls (test fakes, which have no
        BatchHttpRequest)."""
        # Deliberately building the requests inside this method rather than
        # hoisting them: the test fakes return a _Call whose execute() is where
        # faults fire and calls are recorded, so executing the batch through
        # the same objects keeps the fakes honest about what the real client
        # would have sent.
        if len(chunk) == 1 or not hasattr(self.tgt, "_http"):
            applied = 0
            for body, audit_key in chunk:
                applied += self._create_permission(target_id, body, audit_key)
            return applied

        # Use the discovery-document batch endpoint, not the legacy one.
        # googleapiclient's bare `BatchHttpRequest()` falls back to
        # https://www.googleapis.com/batch, which Google turned down -- it now
        # returns 404, and because the fakes never exercised this path the
        # failure went unnoticed until the B4 audit: 20,714/20,714 grant
        # creates failed. `service.new_batch_http_request()` builds the
        # API-specific URI (batchPath from the discovery doc), which is live.
        batch = self.tgt.new_batch_http_request()
        requests = []
        for body, audit_key in chunk:
            requests.append((audit_key, self.tgt.permissions().create(
                fileId=target_id, body=body, sendNotificationEmail=False,
                supportsAllDrives=True, fields="id")))
        outcomes: dict[str, Exception | None] = {}

        def _cb(request_id: str, response, exception) -> None:
            outcomes[request_id] = exception

        for idx, (audit_key, req) in enumerate(requests):
            batch.add(req, request_id=str(idx), callback=_cb)

        try:
            self._retry(lambda: failpoints.hit("drive.acl.granted", batch.execute(), user=self.source_user),
                        label="drive.permissions.create.batch", cost=len(chunk))
        except (PermanentAPIError, RuntimeError) as exc:
            # A whole-batch failure: every grant in the chunk failed. Record
            # them all, like the per-call loop would have.
            for _, audit_key in chunk:
                self.db.log_audit(self.source_user, audit_key, "acl", "FAILED", str(exc))
            self._bump("acl_failed", len(chunk))
            return 0

        # A batch returns HTTP 200 while individual grants inside it fail,
        # so _retry never raises and the adaptive limiter never learns it
        # overshot. Live, that read as 23 upward probes against 1 recorded
        # pushback while 4,657 grants a minute were being rejected for
        # quota: the controller was climbing blind, because the failure path
        # that mattered most was the one it could not see.
        if any(exc is not None and _is_project_quota_rejection(exc)
               for exc in outcomes.values()):
            self._project_limiter.penalise()

        applied = 0
        # `requests` holds (audit_key, request) -- unpack it that way round.
        # This loop had it reversed, binding the HttpRequest object into
        # audit_log's item_id and raising sqlite3.InterfaceError ("Error
        # binding parameter 1") the instant any batched grant failed. So a
        # single rejected permission did not just go unrecorded: it killed
        # the whole user's migration from inside the error handler.
        #
        # Invisible until now because it only fires when a grant actually
        # fails, and no corpus had produced one -- the first shared-drive
        # run did (teamDriveMembershipRequired), and migrated 0 files as a
        # result.
        for idx, (audit_key, _req) in enumerate(requests):
            exc = outcomes.get(str(idx))
            if exc is not None:
                if _is_unreachable_grantee(exc) or _is_server_error(exc) or (
                        chunk[idx][0].get("expirationTime") and _end_date_refused(exc)):
                    # A batch's per-grant failure arrives through Google's
                    # callback, never raised -- so self._retry() above,
                    # which wraps only batch.execute() itself, never sees
                    # it. A freshly created grantee that would have earned
                    # a real retry-with-backoff window on the unbatched
                    # path (long enough, live, for Drive to catch up with
                    # an account the Directory API had created moments
                    # earlier) instead failed on the very first look, with
                    # no chance to propagate. Give it that same chance,
                    # alone, through the path that already knows how to
                    # tell "not propagated yet" from "never will be".
                    body, _ = chunk[idx]
                    applied += self._create_permission(target_id, body, audit_key)
                    continue
                self.db.log_audit(self.source_user, audit_key, "acl", "FAILED", str(exc))
                self._bump("acl_failed")
            else:
                # Record the success, and this is not bookkeeping for its own
                # sake. log_audit upserts on (source_user, item_id,
                # item_type), so a grant that failed under rate limiting and
                # succeeded on a later attempt REPLACES its own FAILED row.
                #
                # Without it the ledger keeps every stumble and none of the
                # recoveries: one live run reported 127,852 failed ACL
                # operations across 2,116 files whose sharing was, on
                # inspection, entirely intact -- 202 grants on the source,
                # 202 on the target. A number that alarming and that wrong
                # is worse than no number, because it sends people to repair
                # something that already worked.
                # The role rides in the detail: the Sharing view reports it, and nothing
                # else in the ledger says what access a grantee was given.
                self.db.log_audit(self.source_user, audit_key, "acl", "SUCCESS",
                                  f"role={chunk[idx][0].get('role')}")
                applied += 1
        return applied

    def _create_permission(self, target_id: str, body: dict,
                           audit_key: str) -> int:
        """A single permissions.create, with the retry/audit bookkeeping that
        has always wrapped it. Returns 1 on success, 0 on failure."""
        # A SAMPLE gets one quick look first. An address with no account yet is given a
        # full backoff window below (about 40 s) in case Drive is catching up with a
        # user created moments ago -- right for a real migration, where they do
        # appear. A sample runs against a target that usually holds only the few users
        # in it, so everyone else the file was shared with never appears, and that
        # window per grant made a "quick" run take hours. Anything that is NOT a
        # missing account still gets the normal retries.
        limits = (0, None) if self.budget.limited else (None,)
        for i, limit in enumerate(limits):
            try:
                put_share(self.tgt, lambda fn, n=limit: self._retry(
                    lambda: failpoints.hit("drive.acl.granted", fn(), user=self.source_user),
                    label="drive.permissions.create", max_retries=n), target_id, body)
                # Same upsert-clears-the-failure reasoning as the batch path.
                self.db.log_audit(self.source_user, audit_key, "acl", "SUCCESS", f"role={body.get('role')}")
                return 1
            except (PermanentAPIError, RuntimeError) as exc:
                grantee = body.get("emailAddress") or (audit_key or "").partition(":")[2]
                if _is_unreachable_grantee(exc) and _in_target_domain(grantee, self.settings):
                    # A colleague, not an outsider: their account comes when they are
                    # migrated, and repair grants this then.
                    self.db.log_audit(self.source_user, audit_key, "acl", OWED_GRANT,
                                      "no account on the target yet; repair grants it "
                                      "once it does: " + str(exc))
                    return 0
                if _is_unreachable_grantee(exc):
                    # Not a failure to retry: no number of attempts creates a
                    # Google account for this address. Named so the report can
                    # say what was lost and why, instead of burying it in a
                    # count of things that look fixable.
                    self.db.log_audit(
                        self.source_user, audit_key, "acl",
                        "SKIPPED_GRANTEE_NOT_ON_GOOGLE",
                        "Drive will not grant access to an address with no Google "
                        "account unless the request emails them, and this "
                        "migration does not send share notifications: " + str(exc))
                    return 0
                if i + 1 < len(limits):
                    continue                      # the quick look failed for another reason: try properly
                self.db.log_audit(self.source_user, audit_key, "acl", "FAILED", str(exc))
                self._bump("acl_failed")
                return 0
        return 0

    def _finish_item(self, item: dict, target_id: str, *, comments: bool = True,
                     resume: bool = False, force_mtime_restore: bool = False,
                     staged: dict | None = None) -> None:
        """Everything done to an item after it lands -- its sharing, its comments -- and
        then the modifiedTime those writes moved.

        Each step stands alone. An exception in one used to escape into
        _sync_with_fallback, which logged it at DEBUG and went on: the modifiedTime was
        never put back and nothing said why. A real verification found half the commented
        Docs and Sheets carrying the migration's timestamp with no warning in the log.

        force_mtime_restore is for a file the CREATE call itself already proved needs
        correcting (a native-format import ignoring modifiedTime entirely, measured
        directly against Drive -- see the download/upload native path) -- the restore
        below only runs when something wrote to the file, and a file with no grants and
        no comments would otherwise never get one.

        The ledger calls an item done the moment it lands, before its sharing has run, so a
        run that died in the middle of the sharing left it looking finished with grants
        missing -- and a resume never went back. The item is therefore marked ACL-PENDING
        first and cleared once the sharing has run; a resume finishes what is still pending
        (`resume`), without re-attempting grants already decided. Only an item that was
        actually interrupted keeps the mark, so a ledger from before this existed reads as
        finished everywhere, as it always did.
        """
        if item.get("mimeType") == FORM_MIME and self.settings.migrate_form_links:
            self._note_form_link(item)
        shareable = item.get("shared") is not False      # an explicit False has nothing to share
        if staged is not None:
            # Comments and sharing were written while the copy sat in the staging drive, and the move that
            # followed carried the modifiedTime (finish_in_staging): only a failure, a forced restore or a
            # commented native's late re-stamp still needs a write here.
            # Comments still count: a commented Doc is re-stamped by Docs minutes after the move, and the late check
            # that puts it back is registered by the restore below (measured on b., 20 Nov 2026).
            touched, failed, sharing_ran, commented = (staged["commented"], staged["failed"], staged["sharing_ran"],
                                                       staged["commented"])
        else:
            touched, failed, sharing_ran, commented = self._write_comments_and_grants(item, target_id, comments, resume)
        writes_applied = touched or (1 if failed else 0) or (1 if force_mtime_restore else 0)
        # A Form's time is re-stamped by the Forms service a little after its rebuild, overwriting a
        # restore that stuck when made (9 Nov 2026: rebuilt Forms read their last edit time while the
        # restore had reported success) -- checked again after it settles, like a commented file.
        late = bool(commented) or item.get("mimeType") == "application/vnd.google-apps.form"
        editors = closed_to(item)[1]      # Google takes this ban only for a file that exists (270)
        self._restore_modified_time(target_id, item, writes_applied or editors, late_bump=late,
                                    also={"downloadRestrictions": True} if editors else None)
        self._apply_lock(target_id, item)
        if shareable and sharing_ran:
            self.db.clear_acl_pending(self.source_user, item["id"])

    def _finish_in_staging(self, item: dict, copy_id: str, comments: bool = True) -> dict:
        """Comments, then sharing, written to the copy while it is still in the staging drive, so the move that
        follows carries the modifiedTime in the same call and no separate restore is needed (fableplan2 Phase 6,
        "one target write per Drive file"). Measured on b. (20 Nov 2026): grants to a colleague and to an outside
        account, and a comment, made in the staging drive survive the move into My Drive, and the time the move
        sets holds -- except a commented Doc, which Docs re-stamps ~4 minutes later (the late check still runs).
        DRIVE_FINISH_IN_STAGING=1 switches it on; off until the A/B on twins says it is right."""
        touched, failed, sharing_ran, commented = self._write_comments_and_grants(item, copy_id, comments, False)
        return {"touched": touched, "failed": failed, "sharing_ran": sharing_ran, "commented": commented}

    def _write_comments_and_grants(self, item: dict, target_id: str, comments: bool, resume: bool):
        """(writes made, any step failed, sharing ran, comments written). Comments first: see _finish_item."""
        shareable = item.get("shared") is not False
        if shareable:
            self.db.mark_acl_pending(self.source_user, item["id"])
        touched, failed, sharing_ran, commented = 0, False, False, 0
        # Comments BEFORE sharing: Drive emails the people who can see a file about a new
        # comment on it, and once shared that includes a client's outside collaborators.
        # Written first, the only one who can see it is the target owner.
        # A Form has no Drive comment threads: the comments API answers it 404 "File not found",
        # which was recorded as a FAILED comment on every Form copied (live, 2026-10-31).
        if comments and self.settings.migrate_comments and item.get("mimeType") != FORM_MIME:
            try:
                commented = self._sync_comments(item["id"], target_id)
                touched += commented
            except QuotaExhausted:
                raise
            except Exception as exc:      # noqa: BLE001
                failed = True
                log.warning("[%s] comments on %s failed after it was copied (%s: %s)",
                            self.source_user, item.get("name"), type(exc).__name__, exc)
        try:
            touched += self._sync_acls(item["id"], target_id, item.get("shared"), resume=resume)
            sharing_ran = True
        except QuotaExhausted:
            raise               # stays pending: the next run finishes it
        except Exception as exc:      # noqa: BLE001
            failed = True
            log.warning("[%s] sharing of %s failed after it was copied (%s: %s); it stays "
                        "marked unfinished and the next run retries it",
                        self.source_user, item.get("name"), type(exc).__name__, exc)
        return touched, failed, sharing_ran, commented

    def _note_form_link(self, item: dict) -> None:
        """Which Sheet this Form writes its responses to. The copy is linked to nothing,
        and no API can link it (linkedSheetId is read-only; Apps Script's setDestination
        cannot run as a delegated account), so the pair is recorded for a person to
        relink -- Migration detail lists it. Read-only; never fails the item."""
        try:
            reader = self.reader or self.source_user
            got = self._retry(lambda: self.auth.api("source", "forms", reader)
                              .forms().get(formId=item["id"], fields="linkedSheetId").execute(),
                              label="forms.get")
        except Exception as exc:      # noqa: BLE001 - a missing link note is not a lost file
            log.info("[%s] could not read the responses Sheet of %s: %s",
                     self.source_user, item.get("name"), exc)
            return
        if got.get("linkedSheetId"):
            self.db.log_audit(self.source_user, item["id"], "form_link", "RELINK_BY_HAND",
                              f"sheet: {got['linkedSheetId']}")

    def _apply_lock(self, target_id: str, item: dict, lock: dict | None = None) -> None:
        """Lock the copy the way the source is locked, last: a locked file refuses
        the writes above. modifiedTime rides in the same update in case the lock
        itself moves it. A lock that cannot be set is logged, never a failure."""
        lock = lock or read_only_lock(item)
        if not lock or self.settings.dry_run:
            return
        body = {"contentRestrictions": [lock]}
        if item.get("_theirs") or item.get("modifiedTime"):
            body["modifiedTime"] = item.get("_theirs") or item["modifiedTime"]
        try:
            self._retry(lambda: self.tgt.files().update(
                fileId=target_id, body=body, supportsAllDrives=True, fields="id",
            ).execute(), label="drive.files.lock")
        except Exception as exc:      # noqa: BLE001
            log.warning("[%s] could not lock %s as the source is locked (%s: %s)",
                        self.source_user, item.get("name"), type(exc).__name__, exc)

    def _verify_modified_times(self) -> None:
        """Put back the modifiedTime of files a late timestamp write moved, once it has landed.

        Measured on a scratch tenant: a comment written to a Google Doc or Sheet moves its
        modifiedTime about three minutes later, to the comment's own write time, overwriting
        a restore made in the meantime. Grants, a bare restore and a bare create never did.
        So a commented file's time is checked only after that has had time to land
        (`mtime_settle_sec` after its last write), and put back if it moved. A real
        migration showed exactly this: half its commented natives carried the migration's
        time, and a single check made straight after the restore repaired only the ones that
        had already been overwritten. Restores made after it has landed held.

        One read per commented file -- reads are the cheap bucket -- and a write only for the
        ones that moved. Files without comments are never checked.
        """
        checks, self._mtime_checks = self._mtime_checks, []
        if not checks or self.settings.dry_run:
            return
        settle = getattr(self.settings, "mtime_settle_sec", 240)
        ready_at = max(ts for _t, _m, ts in checks) + settle
        while not shutdown_requested():
            wait = ready_at - time.time()
            if wait <= 0:
                break
            time.sleep(min(wait, 5))
        if shutdown_requested():
            return
        # Drive can re-stamp a commented file more than once and later than three minutes: F-lost on the VM (28 Nov
        # 2026) saw a PDF re-stamped 8 min after its comment, after the check had put four others back. So a round
        # that found anything moved is followed by another, a settle period later, until a round finds nothing
        # (at most MTIME_RECHECK_ROUNDS) -- only a user whose files are still being re-stamped waits longer.
        rounds = int(getattr(self.settings, "mtime_recheck_rounds", MTIME_RECHECK_ROUNDS))
        for round_no in range(1, rounds + 1):
            fixed = 0
            for target_id, mtime, _ts in checks:
                if shutdown_requested():
                    break
                try:
                    got = self._retry(lambda t=target_id: self.tgt.files().get(
                        fileId=t, fields="modifiedTime", supportsAllDrives=True).execute(),
                        label="drive.files.get.mtime", write=False).get("modifiedTime")
                    if got and got[:19] != mtime[:19]:
                        if keeps(self.settings) and self._edited_since(target_id, _ts):
                            continue      # the person's own edit, made after Bitport's write: its time is right
                        self._retry(lambda t=target_id, m=mtime: self.tgt.files().update(
                            fileId=t, body={"modifiedTime": m}, supportsAllDrives=True,
                            fields="id").execute(), label="drive.files.update.mtime")
                        fixed += 1
                except QuotaExhausted:
                    raise
                except Exception as exc:      # noqa: BLE001 - a missed correction, not a failed migration
                    log.warning("[%s] could not check modifiedTime on %s: %s", self.source_user, target_id, exc)
            log.info("[%s] checked modifiedTime on %d commented file(s), round %d: %d had been moved and were put back",
                     self.source_user, len(checks), round_no, fixed)
            if fixed:
                self._bump("mtime_repaired", fixed)
            if not fixed or round_no == rounds or shutdown_requested():
                break
            again_at = time.time() + settle
            while not shutdown_requested() and time.time() < again_at:
                time.sleep(min(again_at - time.time(), 5))

    def _edited_since(self, target_id: str, ts: float) -> bool:
        try:
            newest = max((t for t, _ in versions(self.tgt, target_id, self._retry)), default="")
        except Exception:      # noqa: BLE001 - unknown: the late re-stamp it is nearly always
            return False
        return newest[:19] > datetime.fromtimestamp(ts + 60, timezone.utc).isoformat()[:19]

    def reapply_acls(self, source_id: str, target_id: str, **kw) -> int:
        """_sync_acls for an item copied earlier -- owed grants, ACL repair, a failure
        resolved. A grant moves the file's modifiedTime to now and _finish_item's restore
        ran long ago: live, 137 of george's files read 4 October after a repair granted
        owed shares. The time put back is the one the copy was made from."""
        n = self._sync_acls(source_id, target_id, **kw)
        if n:
            mtime = next(filter(None, (self.db.last_synced_modified_time(self.source_user, source_id, t)
                                       for t in ("file", "folder", "shortcut"))), None)
            item = {"id": source_id, "modifiedTime": mtime}
            self._their_edit(item, target_id)
            self._restore_modified_time(target_id, item, n)
        return n

    def _restore_modified_time(self, target_id: str, item: dict,
                               writes_applied: int, late_bump: bool = False, also: dict | None = None) -> None:
        """
        Re-assert modifiedTime after every post-create write.

        Granting a permission bumps the file's modifiedTime to now -- verified
        directly against Drive: a file created with modifiedTime=2019 reads
        back as today's date the moment the first grant lands. Since ACLs are
        applied after the copy, every shared file would otherwise show the
        migration date, which quietly breaks "sort by last modified" for
        exactly the files people collaborate on most.

        Writing a comment bumps it the same way, and this originally ran
        *before* comments rather than after -- so the restore was immediately
        undone by the first comment insert. The A/B measured the damage: 97
        files drifted, every one of them native and commented, in both
        transfer modes. Anything that writes to the file after creation has to
        be counted here, which is why the argument is a total and not a
        grant count. An edit somebody made in the new Workspace keeps its own time
        (`_their_edit`). `also`: what else this one update sets.
        """
        mtime = item.get("_theirs") or item.get("modifiedTime")
        if not writes_applied or not mtime or self.settings.dry_run:
            return
        try:
            done = with_carried_fallback(lambda b: self._retry(lambda: self.tgt.files().update(
                fileId=target_id, body=b, supportsAllDrives=True, fields="id,modifiedTime",
            ).execute(), label="drive.files.update.mtime"), {"modifiedTime": mtime, **_as_written(also or {}, item)})
            got = (done or {}).get("modifiedTime")
            # The reply names what Drive stored, so this costs no extra call.
            if got and got[:19] != mtime[:19]:
                log.warning("[%s] modifiedTime on %s did not stick: asked for %s, Drive kept %s",
                            self.source_user, target_id, mtime, got)
            checks = getattr(self, "_mtime_checks", None)
            if late_bump and checks is not None:
                checks.append((target_id, mtime, time.time()))
        except QuotaExhausted:
            raise
        except Exception as exc:      # noqa: BLE001 - was (PermanentAPIError, RuntimeError) only
            log.warning("[%s] could not restore modifiedTime on %s: %s",
                       self.source_user, target_id, exc)


# What lets a file leave for another organisation's shared drive. Measured 2026-10-10 on the
# sandbox pair -- two separate Business Starter customers, the setting at Anyone on both, both
# admins at the root unit: refused (insufficientFilePermissions) for an admin and a plain user
# alike, while the same move inside one organisation went through and the target drive had no
# restriction set. Google lists the control for Enterprise and Education editions. No other
# route kept an id across either: a source shared drive in the middle (moved out by either
# admin, into the target's drive or the target admin's My Drive) was refused the same way, an
# ownership transfer with ownershipChangeAcrossDomainNotPermitted, a pending owner with
# targetUserCannotBePendingOwnerOnFile. On such an edition only a copy crosses.
MOVE_OUT_NEEDS = ("Drive and Docs > Sharing settings > Distributing content outside of the "
                  "organisation set to Anyone or to its own users, AND an edition that lets content "
                  "move to another organisation's shared drive (Google lists it for Enterprise and "
                  "Education; Business Starter refused it even at Anyone)")


def move_preflight(auth, settings, back: bool = False) -> str | None:
    """None when files can move from one tenant to the other; otherwise what to change.

    Google has no read for the "Distributing content outside" setting, so this moves
    a probe: a 1-byte file it creates in the moving side's admin's My Drive, moved
    into a drive it creates on the other side, both deleted after. `back` checks
    target -> source, for move_back.py. The setting can differ per organisational
    unit, so a user's own files can still be refused later; each such file is FAILED
    with the same instruction."""
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaInMemoryUpload

    if not (settings.source_admin and settings.target_admin):
        return "SOURCE_ADMIN and TARGET_ADMIN must both be set to check that files can move"
    if back:
        mover, from_dom, to_dom = settings.target_admin, settings.target_domain, settings.source_domain
        src, tgt = auth.target_drive(mover), auth.source_drive(settings.source_admin, writable=True)
    else:
        mover, from_dom, to_dom = settings.source_admin, settings.source_domain, settings.target_domain
        src, tgt = auth.source_drive(mover, writable=True), auth.target_drive(settings.target_admin)
    drive_id = file_id = None
    holder = src                    # which side holds the probe, for deleting it
    try:
        drive_id = tgt.drives().create(
            requestId=uuid.uuid4().hex, fields="id",
            body={"name": f"{settings.staging_drive_prefix}-MOVE-CHECK"}).execute()["id"]
        tgt.permissions().create(
            fileId=drive_id, supportsAllDrives=True, sendNotificationEmail=False, fields="id",
            body={"type": "user", "role": "organizer", "emailAddress": mover}).execute()
        made = src.files().create(body={"name": "Bitport move check (deletes itself)"},
                                  media_body=MediaInMemoryUpload(b".", "text/plain"),
                                  fields="id,parents").execute()
        file_id = made["id"]
        try:
            src.files().update(fileId=file_id, addParents=drive_id,
                               removeParents=",".join(made.get("parents") or []),
                               supportsAllDrives=True, fields="id").execute()
            holder = tgt
        except HttpError as exc:
            return (f"{from_dom} refused to move a file to {to_dom} "
                    f"(HTTP {getattr(exc.resp, 'status', '?')}). {from_dom} needs "
                    f"{MOVE_OUT_NEEDS}; then run again")
        return None
    except Exception as exc:      # noqa: BLE001 - nothing may move unproven
        return f"could not check that files can move: {type(exc).__name__}: {exc}"
    finally:
        if file_id:
            try:
                holder.files().delete(fileId=file_id, supportsAllDrives=True).execute()
            except Exception as exc:      # noqa: BLE001
                log.warning("move check: could not delete its probe file %s: %s", file_id, exc)
        for attempt in range(3) if drive_id else ():
            try:
                tgt.drives().delete(driveId=drive_id).execute()
                break
            except Exception as exc:      # noqa: BLE001 - just emptied: Drive lags a little
                if attempt == 2:
                    log.warning("move check: could not delete its probe drive %s: %s", drive_id, exc)
                else:
                    time.sleep(3)
