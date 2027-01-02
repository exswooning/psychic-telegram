"""
tools/seed_sandbox.py
=====================
Seeds a **sandbox** source tenant with a realistic organisation: department
trees, project folders, an archive, personal folders, a cross-user sharing
graph, mail between the users, and shared calendar meetings.

By default this targets every user account the tenant actually has, read
live via the Directory API (see `discover_tenant_entries()`) -- not a fixed
5. If SOURCE_ADMIN is not set or the Directory scope has not been granted
yet, it falls back to a fixed 5-user default (`corpus.ORG`) with a printed
note explaining why, so an ordinary run never hard-fails on that alone.
`--users a,b,c` overrides with an explicit list; `--all-users` asks for the
same live discovery but fails loudly instead of falling back, for when you
want to be sure it worked.

Then tears it all down again, so the rehearsal is repeatable.

The sharing graph is the point
------------------------------
Every user owns their own department and project and shares outward. So the
users collectively *see* far more than they collectively *own*, and the union
of what they own equals the corpus exactly once. With `OWNED_ONLY=true` (the
default), a correct migration reproduces that union — no more.

    total files across N target users == total files OWNED across N source users

If the target ends up larger, the engine is duplicating shared-in files once per
recipient, which on a real tenant means paying to store the same deck four times
and confusing everyone about which copy is authoritative.
`tools/rehearsal.py` asserts this equality.

Credentials — read this before running
--------------------------------------
The production source service account is **read-only by design** (see
`config.SOURCE_SCOPES`). Seeding writes, so it needs a different grant. That
friction is deliberate: it makes seeding a production tenant structurally
impossible.

Set `SEED_SA_KEY` to a service account whose client ID has been granted the
write scopes below **in the sandbox source tenant only**.

Safety rails (all three required)
---------------------------------
  1. `--confirm-domain` must exactly match `SOURCE_DOMAIN`
  2. `SANDBOX_MODE=true` must be set
  3. The domain must not appear in `PROTECTED_DOMAINS`

Usage
-----
    export SANDBOX_MODE=true PROTECTED_DOMAINS=yourcompany.com
    python tools/seed_sandbox.py --confirm-domain sandbox-src.example \\
        --scale medium --external-email you@gmail.com
    python tools/seed_sandbox.py --confirm-domain sandbox-src.example --reset

    # Create accounts and fill every licence the trial provides. Needs
    # admin.directory.user (for --create-users) and
    # admin.reports.usage.readonly (for --fit-to-licenses) granted to
    # SEED_SA_KEY's client ID in the sandbox source tenant.
    python tools/seed_sandbox.py --confirm-domain sandbox-src.example \\
        --create-users --fit-to-licenses
"""

from __future__ import annotations

import argparse
import base64
import quopri
import builtins
import concurrent.futures as futures
import io
import json
import uuid
import os
import random
import re
import sys
import threading
import traceback
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import Settings  # noqa: E402
from resilience import retry_on_google_error, AdaptiveRateLimiter  # noqa: E402
from verification_reads import status_of  # noqa: E402
from corpus import ORG, SCALES, CorpusBuilder, stable_seed  # noqa: E402

# The labels seed_gmail() creates. Reset removes exactly these -- deleting
# every user label would take labels the account's owner made themselves.
#
# Not "Archive", and not "Archived" either: both get labels().create()
# rejected with a 400 invalidArgument on every account, 100% reproducible --
# observed live on a real tenant (huge-scale run against
# source.rohitrokaya.com.np, every one of 201 users) across two separate
# sessions. Gmail appears to reserve anything resembling "archive" even
# though it is not a documented system label ID (unlike INBOX, SENT, TRASH,
# etc.), presumably because it collides with the Archive action's own
# internal handling. "Filed" carries no relation to that word at all.
SEED_LABELS = ["Clients", "Clients/Acme", "Clients/Acme/2024",
               "Projects", "Projects/Apollo", "Filed", "Receipts"]

# In-flight API calls per user for Gmail and Calendar.
#
# Deliberately higher than Drive's: Drive caps writes at 3/sec/account (a
# real, non-raiseable wall -- see config.drive_write_qps), but Gmail allows
# ~250 quota units/user/sec, and messages.insert costs 25, so ~10/sec.
# Calendar is similarly looser. Measured serially at ~1.18s per round trip,
# Gmail + Calendar were 44.5% of a user's work and ~39 minutes of pure
# waiting -- a floor no amount of cross-user concurrency could lower,
# because one user is one thread. 8 in flight keeps both services inside
# their quota while removing that stall.
# Gmail/Calendar calls in flight per user.
#
# Safe only because build_services now hands out _PerThreadService: each
# worker resolves its own client, so no httplib2.Http is shared. Setting
# this above 1 without that returned SIGABRT and glibc heap corruption --
# see _PerThreadService for the full account.
#
# 4, not 8: each extra thread builds its own Gmail client, measured at
# ~7 MB, and that memory is what bounds how many USERS can run at once.
# 4 leaf + 4 mail threads costs ~78 MB per user, which is what
# resources.MB_PER_SEED_WORKER now budgets against.
MAIL_CAL_WORKERS = max(1, int(os.getenv("SEED_MAIL_WORKERS", "4")))



def _http(timeout: int):
    """An httplib2 connection that does not take 308 for a redirect. Google answers every chunk of a resumable upload
    but the last with 308 "Resume Incomplete" and no Location, which httplib2 raises as RedirectMissingLocation:
    the 300-user seed died on its first large pool file (VM, 28 Nov 2026). auth._http has done this since 10 Oct."""
    import httplib2
    http = httplib2.Http(timeout=timeout)
    http.redirect_codes = http.redirect_codes - {308}
    return http


def inventory_path(manifest: str) -> str:
    """Beside the manifest: one JSON line per user, written as that user finishes."""
    return os.path.join(os.path.dirname(os.path.abspath(manifest)), "seed_inventory.jsonl")


def _record_inventory(args, result: dict) -> None:
    """What this user was seeded with, the moment it finished. The manifest is written only when the whole seed ends,
    so a run stopped on its last user left no inventory at all; scan_vs_seed.py checks a scan against these lines."""
    try:
        with open(inventory_path(args.manifest), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), **result}, default=str) + "\n")
    except Exception as exc:      # noqa: BLE001 - an inventory line must never fail a seeded user
        print(f"  (inventory line not written: {exc})")


def _is_daily_cap(exc: BaseException) -> bool:
    t = str(exc)
    return "userRateLimitExceeded" in t or "User rate limit exceeded" in t


CAP_BACKOFF_SEC = 3600
_cap_seen_at = 0.0


def _drive_or_owed(build, user: str) -> tuple[dict, bool]:
    """A user's Drive, or -- when Google's daily byte cap (per tenant, measured 29 Nov 2026) refuses it -- Drive owed
    and the rest of the user seeded anyway: mail, calendar, contacts and tasks do not count against that cap, and a
    user abandoned whole left the box's upload line idle for the cap's hours. Not marked done, so a rerun fills it.
    Once refused, every user's Drive is owed without asking for CAP_BACKOFF_SEC: each one otherwise spent the whole
    retry ladder on the cap first, holding a worker, and the seed fell from 16 to 7.6 calls a second (l3novo)."""
    global _cap_seen_at
    if time.time() - _cap_seen_at < CAP_BACKOFF_SEC:
        print(f"  [{user}] Drive owed: Google's daily byte cap refused a copy within the hour; seeding the rest", flush=True)
        return {"owed": "daily cap", "total_files": 0, "folders": 0}, True
    try:
        return build(), False
    except Exception as exc:      # noqa: BLE001 - only the daily cap is carried past; anything else fails the user
        if not _is_daily_cap(exc):
            raise
        _cap_seen_at = time.time()
        print(f"  [{user}] Drive owed: Google's daily byte cap refused it ({str(exc)[-80:]}); seeding the rest", flush=True)
        return {"owed": "daily cap", "total_files": 0, "folders": 0}, True


def _mark_writer(domain: str) -> None:
    """Leave the source guard a mark of this seed's window (source_guard.writer_window): started now, ended at exit.
    A seed over between two of the guard's looks was read back as Bitport's writes (VM #39, 29 Nov 2026)."""
    import atexit
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "logs", "source_writers")
    path = os.path.join(base, f"{(domain or '').lower()}.json")
    now = lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")      # noqa: E731
    mark = {"started": now(), "pid": os.getpid(), "by": "seed_sandbox"}
    try:
        os.makedirs(base, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(mark, fh)
    except OSError as exc:
        print(f"  (source-writer mark not written: {exc})")
        return

    def done():
        try:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({**mark, "ended": now()}, fh)
        except OSError:
            pass
    atexit.register(done)


def _calendar_names(user: str, count: int, names: list) -> list:
    """One name per secondary calendar, never the same twice. Each draws from its own stable seed; two drawing one
    name were one calendar -- the second adopted the first and both sets of events landed in it (scan_vs_seed, VM
    28 Nov 2026: 4 of 28 users). A clash takes the next unused name, so a user whose draws never clashed keeps them."""
    used: list = []
    for i in range(count):
        pick = random.Random(stable_seed(user, 13 + i)).choice(names)
        if pick in used:
            start = names.index(pick)
            free = [n for n in names[start:] + names[:start] if n not in used]
            pick = free[0] if free else f"{pick} {i + 1}"
        used.append(pick)
    return used


def _run_parallel(plans: list, fn, workers: int) -> None:
    """Apply `fn` to pre-planned items on a bounded pool.

    Every caller plans serially first and only performs I/O in `fn`. That
    split is what makes this safe: each seeder holds one `random.Random`
    consumed in a fixed order, so drawing from it inside worker threads
    would both race and change which content lands where.
    """
    if workers <= 1 or len(plans) <= 1:
        for pl in plans:
            fn(pl)
        return
    with futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for fut in futures.as_completed([pool.submit(fn, pl) for pl in plans]):
            fut.result()


SEED_SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/gmail.insert",
    "https://www.googleapis.com/auth/gmail.labels",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/chat.spaces",
    "https://www.googleapis.com/auth/chat.messages",
    # build_people_tasks() builds the People and Tasks clients with this same
    # list, so without these two `seed_contacts` and `seed_tasks` fail with
    # unauthorized_client no matter what the Admin Console has authorised --
    # and both are written to swallow their own exceptions into a `note`, so
    # the run reports success and simply produces no contacts and no tasks.
    # That is precisely the shape of gap coverage_audit exists to surface.
    "https://www.googleapis.com/auth/contacts",
    "https://www.googleapis.com/auth/tasks",
]

# Permanent deletion, which gmail.modify cannot do -- it can only trash.
#
# Kept OUT of SEED_SCOPES and requested on its own credential, exactly like
# GROUP_WRITE_SCOPE: a token request fails whole if any scope in it is
# ungranted, so folding this into the main list would take the entire seed
# down on every tenant that has not granted it. Asked for separately, an
# ungranted grant costs only the purge.
#
# It is also the broadest scope here by a distance -- full mailbox access,
# where everything else is insert/labels/modify. That is the honest price of
# emptying Trash and the reason it stays opt-in rather than being folded in
# quietly.
GMAIL_PURGE_SCOPE = "https://mail.google.com/"

# chat.spaces covers create/list/patch but NOT delete, so reset_chat's
# spaces().delete() returns 403 under SEED_SCOPES alone -- which is why a
# reset reported "0 chat spaces" for 201 users while all 200 stayed up.
#
# NOT folded into SEED_SCOPES, for the same reason contacts/tasks are not
# (see build_people_tasks below): a scope the Admin Console has not granted
# fails the ENTIRE token exchange, so adding it unconditionally breaks
# drive/gmail/calendar seeding too. Confirmed live the moment it was tried:
#
#     FAIL seed write scopes -> unauthorized_client: Client is unauthorized
#     to retrieve access tokens using this method
#
# Grant it to the seeder's client id in the Admin Console, then set
# CHAT_ALLOW_DELETE=true. Until then the reset says out loud that it could
# not delete, instead of printing 0 and looking clean.
CHAT_DELETE_SCOPE = "https://www.googleapis.com/auth/chat.delete"


def seed_scopes(settings=None) -> list[str]:
    """SEED_SCOPES, plus chat.delete only once it has been granted."""
    scopes = list(SEED_SCOPES)
    if getattr(settings, "chat_allow_delete", False):
        scopes.append(CHAT_DELETE_SCOPE)
    return scopes


# Same isolation reasoning as REPORTS_SCOPE below: creating groups is opt-in
# (--groups), and a scope the Admin Console has not authorised makes EVERY
# delegated call fail with unauthorized_client -- so this is used to build a
# directory client of its own rather than folded into SEED_SCOPES.
#
# Groups are the gap that mattered most in this corpus. Without them nothing
# seeded a group-typed Drive ACL, so the whole group-sharing path -- the one
# a real tenant's permission model is actually built on -- had no test data
# at all, and groups_engine.py could not be exercised end to end.
GROUP_WRITE_SCOPE = "https://www.googleapis.com/auth/admin.directory.group"

# Not part of SEED_SCOPES on purpose. `--fit-to-licenses` is opt-in, and
# adding a scope the Admin Console has not authorised makes *every* delegated
# call fail with `unauthorized_client` (see config.py's scope comments). So
# the reports service is built with this scope only, and only when the user
# asks for licence fitting.
REPORTS_SCOPE = "https://www.googleapis.com/auth/admin.reports.usage.readonly"

# Same isolation reasoning as REPORTS_SCOPE: `--all-users` is opt-in and reads
# the Directory API only, so it is built with this scope alone rather than
# folded into SEED_SCOPES or DIRECTORY_WRITE_SCOPE.
DIRECTORY_READONLY_SCOPE = "https://www.googleapis.com/auth/admin.directory.user.readonly"

# Same isolation reasoning as GROUP_WRITE_SCOPE: `--gmail-settings` is
# opt-in, so vacation/POP/IMAP/forwarding/delegates get a client of their
# own rather than widening SEED_SCOPES for every tenant regardless of
# whether it has granted either. gmail_engine.py's _migrate_delegates()
# needs SHARING specifically -- BASIC alone 403s on delegates().list().
GMAIL_SETTINGS_SCOPE = "https://www.googleapis.com/auth/gmail.settings.basic"
GMAIL_SHARING_SCOPE = "https://www.googleapis.com/auth/gmail.settings.sharing"

# customerUsageReports `accounts:` parameters, one (total, used) pair per
# edition. Google has kept these legacy edition names for current Google
# Workspace editions, and an org holds exactly one edition -- so only one pair
# is ever populated, and summing across all of them yields the org's numbers.
SEAT_PARAMS = [
    ("apps_total_licenses", "apps_used_licenses"),
    ("gsuite_basic_total_licenses", "gsuite_basic_used_licenses"),
    ("gsuite_enterprise_total_licenses", "gsuite_enterprise_used_licenses"),
    ("gsuite_unlimited_total_licenses", "gsuite_unlimited_used_licenses"),
]

# Localparts for the generated users that fill unused licence seats.
GENERATED_LOCALPARTS = [
    "fiona", "george", "hannah", "ivan", "jane", "kyle", "lara", "mike",
    "nina", "oliver", "priya", "quinn", "ravi", "sarah", "tom", "uma",
    "victor", "wendy", "xander", "yara", "zane",
]


# ======================================================================
# Safety
# ======================================================================
def assert_sandbox(settings: Settings, confirm_domain: str) -> None:
    domain = settings.source_domain.lower()

    if os.getenv("SANDBOX_MODE", "").lower() != "true":
        sys.exit("REFUSING: set SANDBOX_MODE=true to run destructive seeding.")
    if confirm_domain.lower() != domain:
        sys.exit(
            f"REFUSING: --confirm-domain '{confirm_domain}' does not match "
            f"SOURCE_DOMAIN '{settings.source_domain}'."
        )
    # domain_guard, not the environment variable this used to read. Every
    # configured domain is protected the moment the setup wizard writes it,
    # so a client tenant is refused here without anyone having remembered
    # to add it to a list. A sandbox is the declared exception, revoked by
    # name and on the record.
    import sys as _sys
    _sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import domain_guard

    refusal = domain_guard.refuse_reason(domain, "Seeding")
    if refusal:
        sys.exit("REFUSING: " + refusal)
    print(f"Sandbox guard passed for {domain}.")


# ======================================================================
# Media + retry helpers (module level so tests can substitute them)
# ======================================================================
# print() is not atomic. It writes the text and the newline as separate
# calls, so 30 seeding threads splice records onto each other's lines:
#
#   [seeduser115@...] starting (Engineering)  ! seeduser104@... FAILED: ...
#
# Live, 75 failures reached the transcript as 17 that any ^-anchored parser
# could see -- 58 were glued onto a "starting" line -- and the progress bar
# read 8% off the 17, on a run where nothing had succeeded at all.
#
# Shadowing print for this module rather than editing 94 call sites: the
# lock has to hold at every one of them, and one that is missed stays
# invisible until a transcript is unreadable again.
_PRINT_LOCK = threading.Lock()
_unlocked_print = builtins.print


def print(*args, **kwargs):      # noqa: A001 - deliberate module-level shadow
    with _PRINT_LOCK:
        _unlocked_print(*args, **kwargs)


def _media(data: bytes, mimetype: str):
    from googleapiclient.http import MediaIoBaseUpload

    return MediaIoBaseUpload(io.BytesIO(data), mimetype=mimetype,
                             resumable=len(data) > 5 * 1024 * 1024)


# ======================================================================
# Storage top-up — filler files, purely to reach a target quota usage.
#
# Nothing about realistic document variety helps here: the office-document
# corpus above averages tens of KB per file (confirmed by measurement against
# a live tenant this session), so reaching tens of GB through that content
# alone would mean hundreds of thousands of files per user -- impractical to
# generate, upload, and later migrate within any reasonable time, and it
# would say nothing about storage limits that a much smaller number of large
# files does not already say better.
# ======================================================================
_FILLER_CHUNK_BYTES = 50 * 1024 * 1024   # 50 MB per filler file
_filler_blob_cache: bytes | None = None

# What a fill run has actually put into Drive, across every worker thread, and
# how much it set out to. Real counters: the heartbeat reports them, so a run
# that will take days reads as "690 GB of 107,000 GB" instead of "0/300" for
# two hours -- which is indistinguishable from a hung one.
_fill_lock = threading.Lock()
# users: how many users' fills are planned (or settled), of users_total in the
# job -- the planned bytes are this job's whole fill only once they are equal.
_fill_totals = {"uploaded": 0, "planned": 0, "users_total": 0}
_fill_users: set = set()


def _fill_note(uploaded: int = 0, planned: int = 0, user: str | None = None) -> None:
    with _fill_lock:
        _fill_totals["uploaded"] += uploaded
        _fill_totals["planned"] += planned
        if user:
            _fill_users.add(user)


# The content half of the job, counted in steps: one per service this job seeds,
# per user, known before anything starts. A user that ends -- done or failed --
# settles its own, so a failure never leaves the count short of its total
# (attempted, not succeeded: the same rule as the users count).
_steps = {"per_user": 0, "users": 0, "done": {}}


def _content_step(user: str, wanted: bool) -> None:
    if wanted:
        with _fill_lock:
            _steps["done"][user] = _steps["done"].get(user, 0) + 1


def _content_settle(user: str) -> None:
    with _fill_lock:
        _steps["done"][user] = _steps["per_user"]


_SEED_RUN: dict = {}


def _save_seed_metrics(settings: Settings) -> None:
    """This seed's numbers kept in the account's ledger, as a migration's are,
    labelled with the domain it seeds -- the Metrics page's run cards read them.
    Never raises: a seed is not stopped for want of a statistic."""
    try:
        import metrics
        from db import MigrationDB
        snap = metrics.METRICS.snapshot()
        if not snap.get("calls") or not getattr(settings, "db_path", None):
            return
        if not _SEED_RUN:
            _SEED_RUN.update(kind="seed", pid=os.getpid(),
                             started_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                             source_domain=settings.source_domain, target_domain=None)
        snap["pid"] = os.getpid()
        snap["run_kind"] = "seed"
        snap["run_started_at"] = _SEED_RUN["started_at"]
        snap["elapsed_sec"] = max(0.0, time.time() - _SEED_RUN.get("started_epoch", time.time()))
        db = MigrationDB(settings.db_path)
        try:
            # Keep the same bounded snapshot series the migration flusher
            # writes. The per-run summary is useful after the hour of samples
            # rolls over, but it cannot explain a phase's changing limits.
            db.record_metrics(snap)
            db.record_run_summary(_SEED_RUN, snap)
        finally:
            db.close()
    except Exception:      # noqa: BLE001
        pass


def content_progress_line() -> str:
    """" -- content: 5 of 8 steps", or nothing when this job seeds no content."""
    with _fill_lock:
        total = _steps["per_user"] * _steps["users"]
        done = sum(min(v, _steps["per_user"]) for v in _steps["done"].values())
    return f" -- content: {done:,} of {total:,} steps" if total else ""


# Trim -- the reverse of a fill, for accounts that ended up above their share.
#
# A mistaken fill once treated Drive's pooled tenant limit as one account's
# ceiling and wrote ~3 TB into a dozen accounts. Storage is pooled, so that
# excess starves every account still to be filled. This removes it again, and
# is deliberately narrow: it can only ever delete a file that
#   - is named exactly filler-NNNN.bin (what top_up_storage() writes),
#   - is owned by the account, and
#   - sits inside a folder named MIGRATION-TEST (where the filler is put),
# whole files at a time, and stops once the account is back at its share.
# Anything else -- seeded documents, mail, a large mailbox -- is never touched.
_FILLER_NAME = re.compile(r"^filler-\d{4,}\.bin$")
_FILLER_FOLDER = "MIGRATION-TEST"
_trim_totals = {"planned": 0, "done": 0}


def _trim_note(planned: int = 0, done: int = 0) -> None:
    with _fill_lock:
        _trim_totals["planned"] += planned
        _trim_totals["done"] += done


def trim_progress_line() -> str:
    with _fill_lock:
        plan, done = _trim_totals["planned"], _trim_totals["done"]
    return f" -- {done / 1e9:,.1f} GB removed of {plan / 1e9:,.1f} GB to remove" if plan else ""


def trim_filler(drive, settings: Settings, user: str, share_bytes: int | None,
                apply: bool = False) -> dict:
    """Bring one account back to its own storage share by deleting filler.

    A preview unless `apply`: it reports exactly what it would delete. Deleted
    permanently (trash counts toward usage, so trashing would free nothing).
    """
    from config import FOLDER_MIME

    retry = _retry_factory(settings, limiter=_seed_drive_limiter(settings))
    m = {"usage_bytes": 0, "excess_bytes": 0, "files": 0, "bytes": 0, "note": "",
         "planned_files": 0, "planned_bytes": 0}
    if not share_bytes:
        m["note"] = "storage share unknown (licence not recognised) -- left alone"
        return m
    quota = retry(lambda: drive.about().get(fields="storageQuota").execute())().get("storageQuota", {})
    own = quota.get("usageInDrive")
    if own is None:
        m["note"] = "own usage not reported -- left alone"
        return m
    usage = int(own) + int(quota.get("usageInDriveTrash") or 0)
    excess = usage - share_bytes
    m["usage_bytes"], m["excess_bytes"] = usage, max(0, excess)
    if excess <= 0:
        m["note"] = "at or under its share"
        return m

    in_folder: dict[str, bool] = {}

    def in_filler_folder(parents) -> bool:
        for pid in parents or []:
            if pid not in in_folder:
                meta = retry(lambda p=pid: drive.files().get(
                    fileId=p, fields="name", supportsAllDrives=True).execute())()
                in_folder[pid] = meta.get("name") == _FILLER_FOLDER
            if in_folder[pid]:
                return True
        return False

    picked: list[dict] = []
    picked_bytes, token = 0, None
    while picked_bytes < excess:
        resp = retry(lambda t=token: drive.files().list(
            q=f"name contains 'filler' and mimeType != '{FOLDER_MIME}' and 'me' in owners",
            spaces="drive", pageSize=1000, pageToken=t, supportsAllDrives=True,
            fields="nextPageToken, files(id,name,size,parents)").execute())()
        for f in resp.get("files", []):
            if picked_bytes >= excess:
                break
            if not _FILLER_NAME.match(f.get("name") or "") or not f.get("size"):
                continue
            if not in_filler_folder(f.get("parents")):
                continue
            picked.append(f)
            picked_bytes += int(f["size"])
        token = resp.get("nextPageToken")
        if not token:
            break
    m["planned_files"], m["planned_bytes"] = len(picked), picked_bytes
    if picked_bytes < excess:
        m["note"] = (f"only {picked_bytes / 2**30:.1f} of the {excess / 2**30:.1f} GB over its "
                     "share is filler; the rest is other content and was left")
    _trim_note(planned=picked_bytes)
    if apply:
        for f in picked:
            try:
                retry(lambda i=f["id"]: drive.files().delete(
                    fileId=i, supportsAllDrives=True).execute())()
            except Exception as exc:  # noqa: BLE001
                if status_of(exc) != 404:      # already gone is the goal, not a failure
                    raise
            m["files"] += 1
            m["bytes"] += int(f["size"])
            _trim_note(done=int(f["size"]))
    return m


def _throttle_note() -> str:
    """How much of the run is Google saying no, as a heartbeat suffix:
    ", 12.3 req/s, 45 retried (1.2%)". Empty before any call has been made.

    Every seeded call goes through resilience.retry_on_google_error, which
    records retries per label. Nothing printed them, so "are we rate-limited
    or is the box slow?" could only be guessed at. Live, per-user wall time
    grew 68 -> 100 minutes while CPU sat at a third of one core and memory
    never swapped: everything the box could say said "not me", and the one
    thing that could answer was being collected and thrown away.
    """
    try:
        import metrics

        snap = metrics.METRICS.snapshot()
        calls = snap.get("calls") or 0
        if not calls:
            return ""
        retries = snap.get("retries") or 0
        return (f", {calls:,} calls so far, {snap['requests_per_sec']:.1f} req/s"
                f", {retries:,} retried ({100 * retries / calls:.1f}%)")
    except Exception:      # noqa: BLE001 - never break a heartbeat
        return ""


def fill_progress_line() -> str:
    """The heartbeat's suffix ("-- 690.2 GB uploaded of 106,800 GB planned"),
    or nothing before any fill has started."""
    with _fill_lock:
        up, plan = _fill_totals["uploaded"], _fill_totals["planned"]
    if not plan:
        return ""
    with _fill_lock:
        users, of = len(_fill_users), _fill_totals["users_total"]
    who = f", {users:,} of {of:,} user(s) planned" if of else ""
    return f" -- {up / 1e9:,.1f} GB uploaded of {plan / 1e9:,.1f} GB planned{who}"


def _filler_blob() -> bytes:
    """
    50 MB of random bytes, generated once and reused for every filler file
    across every user.

    Was 200 MB; a real run reproducibly hit "Redirected but the response is
    missing a Location: header" (a resumable-upload protocol error) on
    every single user's top-up pass, on a modest, likely bandwidth-limited
    VPS. A smaller resumable session spends less time in flight and is
    less exposed to whatever timeout or connection issue triggers that --
    see seed_one_user()'s comment on the connection-reuse half of this fix.

    The content has to exist to occupy storage; what it contains does not
    matter, since nothing reads it back. Generating a fresh 200 MB via
    os.urandom() per file would mean ~150 GB worth of RNG output for a
    30 GB x 5-user run, which costs real CPU time for a property (randomness)
    nothing here needs. Immutable bytes are cheap to share.
    """
    global _filler_blob_cache
    if _filler_blob_cache is None:
        _filler_blob_cache = os.urandom(_FILLER_CHUNK_BYTES)
    return _filler_blob_cache


def top_up_storage(drive, settings: Settings, user: str, target_gb: float | None,
                   media_fn=None, fill_percent: float = 100.0,
                   account_limit_bytes: int | None = None) -> dict:
    """
    Adds large filler files until this user's OWN Drive storage
    (storageQuota.usageInDrive, plus trash) reaches its target.

    Not storageQuota.usage, and not .limit: on a pooled tenant BOTH are the
    whole tenant's figures, identical for every user (2,362 GiB used of
    9,000 GiB, read from four different accounts). Compared against one
    account's 30 GB share, the pool's usage made every account look already
    over target, so a "fill to 100%" wrote nothing at all. usageInDrive is the
    one that differs per user (0.28, 0.27, 0.55 GiB in the same reads).

    target_gb=None means "a percentage of this ACCOUNT'S share" --
    fill_percent of account_limit_bytes, which the caller reads from the
    account's licence (Business Starter 30 GB, Standard 2 TB, Plus 5 TB).

    NOT storageQuota.limit. Workspace storage is pooled, and Drive reports
    the whole TENANT's pool as every user's limit -- 300 Starter accounts
    all report 300 x 30 GiB. Read as one account's ceiling it sent each of
    12 concurrent workers after 9 TB, ~1.4 TB written in four hours with no
    user anywhere near done. With no licence share known there is nothing
    honest to take a percentage OF, so the account is skipped and says why.
    A fixed target_gb is still honoured when given, for "at least N GB" -- a
    different, narrower request than the percentage mode.

    Filler lives inside a folder named exactly "MIGRATION-TEST" -- the same
    name reset_drive() already matches on -- so resetting the seeded corpus
    removes the filler too, with no separate reset path to write or maintain.

    The one caveat worth stating rather than discovering later: a user's
    mailbox is not counted here at all (the Drive API has no per-user Gmail
    figure on a pooled tenant), so an account with a large mailbox ends up
    over its share by about that much. Re-running with --top-up-only is
    safe -- that flag skips every other seeding step and only checks and tops
    up storage, so it never duplicates mail, drive
    content, or anything else.
    """
    from config import FOLDER_MIME

    media_fn = media_fn or _media
    retry = _retry_factory(settings, limiter=_seed_drive_limiter(settings))
    m = {"filler_files": 0, "filler_bytes": 0, "usage_before_gb": 0.0,
        "usage_after_gb": 0.0, "note": ""}
    planned = None
    try:
        about = retry(lambda: drive.about().get(
            fields="storageQuota").execute())()
        quota = about.get("storageQuota", {})
        own = quota.get("usageInDrive")
        usage = (int(own) + int(quota.get("usageInDriveTrash") or 0)
                 if own is not None else int(quota.get("usage") or 0))
        limit = quota.get("limit")
        m["usage_before_gb"] = round(usage / 1e9, 2)

        if target_gb is None:
            if not account_limit_bytes:
                m["note"] = ("this account's own storage share is unknown "
                            "(licence not recognised) -- not filled; the "
                            "tenant's pooled limit is not a per-account one")
                m["usage_after_gb"] = m["usage_before_gb"]
                return m
            target_bytes = int(account_limit_bytes * fill_percent / 100)
            m["note"] = (f"{fill_percent:.0f}% of this account's "
                        f"{account_limit_bytes / 2**30:,.0f} GB share")
        else:
            target_bytes = int(target_gb * 1e9)
            if limit and int(limit) < target_bytes:
                # The account's own licence ceiling is lower than what was
                # asked for. Filling further would just fail partway through
                # with storageQuotaExceeded once the real limit is hit.
                target_bytes = int(limit)
                m["note"] = (f"target capped at the account's own licence limit "
                            f"({int(limit) / 1e9:.1f} GB)")

        remaining = target_bytes - usage
        if remaining <= 0:
            m["usage_after_gb"] = m["usage_before_gb"]
            return m
        _fill_note(planned=remaining, user=user)
        planned = remaining

        root = retry(lambda: drive.files().create(
            body={"name": "MIGRATION-TEST", "mimeType": FOLDER_MIME,
                 "parents": ["root"]}, fields="id").execute())()
        folder_id = root["id"]

        # One grant each on the folder, inherited by every filler file
        # created under it -- domain-wide already covers every org member
        # (>= 10 with the tenant's real headcount), so this is not repeated
        # per file, which would multiply API calls by however many filler
        # files this run creates for no additional coverage.
        try:
            if not getattr(settings, "seed_solo", False):
                retry(lambda: drive.permissions().create(
                    fileId=folder_id, sendNotificationEmail=False,
                    body={"type": "domain", "role": "reader",
                         "domain": settings.source_domain,
                         "allowFileDiscovery": True}).execute())()
            retry(lambda: drive.permissions().create(
                fileId=folder_id, sendNotificationEmail=False,
                body={"type": "user", "role": "reader",
                     "emailAddress": "aryan@nestnepal.com.np"}).execute())()
        except Exception as exc:  # noqa: BLE001
            print(f"  ! could not share filler folder for {user}: {exc}")

        blob = _filler_blob()
        chunk = len(blob)
        n_full, remainder = divmod(remaining, chunk)
        i = -1
        for i in range(int(n_full)):
            retry(lambda i=i: drive.files().create(
                body={"name": f"filler-{i:04d}.bin", "parents": [folder_id]},
                media_body=media_fn(blob, "application/octet-stream"),
                fields="id").execute())()
            m["filler_files"] += 1
            m["filler_bytes"] += chunk
            _fill_note(uploaded=chunk)
        if remainder > 1024 * 1024:      # skip a leftover under 1 MB
            retry(lambda: drive.files().create(
                body={"name": f"filler-{i + 1:04d}.bin", "parents": [folder_id]},
                media_body=media_fn(blob[:int(remainder)], "application/octet-stream"),
                fields="id").execute())()
            m["filler_files"] += 1
            m["filler_bytes"] += int(remainder)
            _fill_note(uploaded=int(remainder))

        m["usage_after_gb"] = round((usage + m["filler_bytes"]) / 1e9, 2)
    except Exception as exc:  # noqa: BLE001
        m["note"] = f"storage top-up failed: {exc}"
        print(f"  ! top-up for {user}: {exc}")
        if planned is not None:
            _fill_note(planned=-(planned - m["filler_bytes"]))
    finally:
        if planned is None:
            _fill_note(user=user)        # nothing to add: planned, at zero
    return m


_SEED_DRIVE_LIMITER: AdaptiveRateLimiter | None = None
_CEILING_FLOOR = float(os.getenv("SEED_DRIVE_CEILING_FLOOR", "5.0"))   # calls/s a learned ceiling may not go under
_SEED_DRIVE_LIMITER_LOCK = threading.Lock()


def _seed_drive_limiter(settings: Settings) -> AdaptiveRateLimiter:
    """One process-global, adaptive budget for every Drive call this seed
    run makes, however many users' leaf threads happen to be issuing them.

    Drive's write ceiling is per ACCOUNT (the tenant being seeded), not per
    user, so sizing leaf threads from `resources.DRIVE_WRITES_PER_SEC` and
    then never pacing them was only half the fix -- and that constant is
    itself a correction made by hand three times already (1.18s -> 5.4s ->
    15.0s round trips, per resources.SEED_LEAF_SECONDS's own comment), the
    exact shape drive_engine._project_limiter already fixed on the
    migration side: a guess, discovered and then remembered instead.

    Unlike a fixed RateLimiter, acquire() here is what makes pacing
    proactive -- _retry_factory's retry_on_google_error only reacted to a
    429 after Google had already sent it. A burst of leaf threads across
    several concurrent users now shares one real budget instead of each
    independently firing at the assumed rate and letting the retry ladder
    absorb whatever it undercounted.
    """
    global _SEED_DRIVE_LIMITER
    with _SEED_DRIVE_LIMITER_LOCK:
        if _SEED_DRIVE_LIMITER is None:
            import resources
            guess = resources.DRIVE_WRITES_PER_SEC
            # A runaway guard, not the intended operating point -- same
            # reasoning as drive_engine._project_limiter's own ceiling.
            # DRIVE_WRITES_PER_SEC is already a real measurement (not a
            # cold guess), so the starting RATE is trusted; the ceiling
            # just has to be generously above it for AIMD to have room to
            # discover a higher real number, the way the migration side's
            # did (200 -> confirmed several hundred).
            starting_ceiling = float(os.getenv("SEED_DRIVE_CEILING", "20.0"))
            db_conn = None
            try:
                import db as db_module
                db_conn = db_module.MigrationDB(settings.db_path)
                learned = db_conn.load_rate_ceiling("seed")
                if learned is not None:
                    # min(), never above the configured guard -- a stale or
                    # bogus learned value must not start a run hotter than
                    # the deliberately conservative default would.
                    # Never below a floor: a.'s daily byte cap refuses with the same bytes as a pacing
                    # refusal, so it taught the limiter 0.24 calls/s (saved 30 Nov 2026) and every pass after
                    # it crawled (pass 3: 40-70 min a user, adding nothing, CPU idle).
                    starting_ceiling = min(starting_ceiling, max(learned, _CEILING_FLOOR))
            except Exception as exc:  # noqa: BLE001 - advisory only; a
                # broken read must never stop a seed from starting.
                print(f"  ! could not read a learned seed rate ceiling: {exc}")

            def _on_change(kind: str, before: float, after: float,
                          d=db_conn) -> None:
                if kind == "backoff" and d is not None:
                    try:
                        d.save_rate_ceiling("seed", max(_SEED_DRIVE_LIMITER.ceiling, _CEILING_FLOOR))
                    except Exception as exc:  # noqa: BLE001 - advisory only
                        print(f"  ! could not persist the learned seed rate "
                              f"ceiling: {exc}")

            _SEED_DRIVE_LIMITER = AdaptiveRateLimiter(
                guess, floor=max(0.2, guess / 8.0),
                ceiling=starting_ceiling, on_change=_on_change)
    return _SEED_DRIVE_LIMITER


def _retry_factory(settings: Settings, limiter: AdaptiveRateLimiter | None = None):
    """Wrap a Drive/Gmail/Calendar/Chat/Contacts/Tasks call with retry.

    `limiter`, when given, also paces the call proactively (see
    _seed_drive_limiter) and feeds it both a mid-ladder quota rejection
    (retry_on_google_error's own on_quota_rejection hook, so a burst of
    concurrent leaf threads all learn from the FIRST rejection rather than
    each grinding through their own ladder deaf to it -- see
    resilience.retry_on_google_error's docstring) and a final one the
    ladder gave up on. Left unset for every non-Drive call site: Drive is
    the one service with a documented, correction-by-hand write ceiling
    behind it (see resources.DRIVE_WRITES_PER_SEC); Gmail/Calendar/Chat/
    Contacts/Tasks have no such finding and keep exactly their old,
    reactive-only behaviour.
    """
    def wrap(fn):
        wrapped = retry_on_google_error(
            max_retries=settings.max_retries,
            base_delay=settings.base_backoff,
            max_delay=settings.max_backoff,
            on_quota_rejection=limiter.penalise if limiter else None,
        )(fn)
        if limiter is None:
            return wrapped

        def paced():
            limiter.acquire()
            try:
                return wrapped()
            except Exception as exc:
                # The limiter cannot adapt to pushback it never hears
                # about. Only a real quota rejection counts -- a 404 or a
                # permission error says nothing about pacing.
                from drive_engine import _is_quota_rejection
                if _is_quota_rejection(exc):
                    limiter.penalise()
                raise

        return paced

    return wrap


def _iso(days_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


# ======================================================================
# Gmail — mail between the five users
# ======================================================================
def _rfc822(subject: str, sender: str, to: str, days_ago: int,
            body: str = "", msg_id: str = "", in_reply_to: str = "",
            cc: str = "", attachment_kb: int = 0, html: str = "") -> bytes:
    date = (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime(
        "%a, %d %b %Y %H:%M:%S +0000"
    )
    headers = [
        # uuid4, not hash(subject + sender). Subjects and senders come from
        # small pools, so that hash collided constantly: distinct messages
        # shipped with the same Message-ID, which is what the engine's
        # duplicate guard and DMS both dedupe on. On a real target it looked
        # like 72 duplicated messages for one user, worst case 7 copies --
        # all of them different mail wearing the same name.
        f"Message-ID: <{msg_id or uuid.uuid4().hex}@seed.test>",
        f"From: {sender}", f"To: {to}", f"Date: {date}",
        f"Subject: {subject}", "MIME-Version: 1.0",
    ]
    if cc:
        headers.append(f"Cc: {cc}")
    if in_reply_to:
        headers += [f"In-Reply-To: <{in_reply_to}@seed.test>",
                    f"References: <{in_reply_to}@seed.test>"]

    body = body or "Recorded for audit. See the linked document for detail."
    if attachment_kb:
        b = "----seedboundary"
        blob = base64.b64encode(os.urandom(attachment_kb * 1024)).decode()
        headers.append(f'Content-Type: multipart/mixed; boundary="{b}"')
        parts = [f"--{b}", "Content-Type: text/plain; charset=UTF-8", "", body,
                 f"--{b}", "Content-Type: application/octet-stream",
                 'Content-Disposition: attachment; filename="payload.bin"',
                 "Content-Transfer-Encoding: base64", "", blob, f"--{b}--", ""]
        return ("\r\n".join(headers + [""] + parts)).encode()

    if html:
        # Quoted-printable on purpose. It is how real HTML mail arrives, and
        # it is the shape that breaks a naive link rewriter: QP folds at 76
        # characters, which lands mid-id on a Drive URL, so a regex run over
        # the raw MIME sees two fragments and matches neither. Seeding it
        # means any regression in link_rewrite.py fails against live mail
        # rather than only in unit tests.
        headers += ["Content-Type: text/html; charset=UTF-8",
                    "Content-Transfer-Encoding: quoted-printable"]
        payload = quopri.encodestring(html.encode()).decode("ascii")
        return ("\r\n".join(headers + ["", payload, ""])).encode()

    headers.append("Content-Type: text/plain; charset=UTF-8")
    return ("\r\n".join(headers + ["", body, ""])).encode()


# Every URL shape Drive hands out. A migrated message keeps these verbatim,
# and they name the *source* file by id -- so after the source tenant is
# deleted every one of them 404s unless REWRITE_DRIVE_LINKS repointed it.
# The corpus had none at all, which meant that whole failure mode, and the
# code that fixes it, could not be exercised against a live tenant.
def _a_peer(rng, peers: list[str], fallback: str = "") -> str:
    """A random colleague, or `fallback` when the user has none.

    Every seeder here assumed a five-user org and reached into `peers`
    directly. Seeding a named subset -- one or two users, which is how you
    check a change -- leaves it empty, and each of those becomes an
    IndexError inside a worker thread. They surface one run at a time, eight
    minutes apart, because the first crash hides the next.
    """
    return rng.choice(peers) if peers else fallback


def _drive_link(file_id: str, shape: int = 0) -> str:
    return [f"https://docs.google.com/document/d/{file_id}/edit",
            f"https://drive.google.com/open?id={file_id}",
            f"https://drive.google.com/file/d/{file_id}/view",
            f"https://drive.google.com/drive/folders/{file_id}"][shape % 4]


def _big_attachment_body(file_id: str) -> str:
    """What Gmail actually sends when an attachment is too large.

    Above 25 MB Gmail does not attach the file. It uploads it to Drive,
    puts a /file/d/<id>/view link in the body with ?usp=drive_web, and
    grants the recipients access. That link is the one shape a real tenant
    produces in bulk, and the one whose rewrite decides whether migrated
    mail still reaches its attachments.
    """
    return ("Sending this over Drive -- it was too large to attach.\r\n\r\n"
            f"    https://drive.google.com/file/d/{file_id}/view?usp=drive_web"
            "\r\n\r\nLet me know if you cannot open it.")


def _linked_body(file_id: str, shape: int) -> str:
    return ("Recorded for audit. See the linked document for detail:\r\n\r\n"
            f"    {_drive_link(file_id, shape)}\r\n\r\nThanks.")


def _linked_html(file_id: str) -> str:
    # &amp; because that is how a query separator arrives inside an href --
    # a rewriter matching only on a bare & misses every HTML mail.
    return ("<html><body><p>Latest numbers are in "
            f'<a href="https://drive.google.com/uc?export=view&amp;id={file_id}">'
            "this sheet</a>, and the folder is "
            f'<a href="https://drive.google.com/drive/folders/{file_id}">here</a>.'
            "</p></body></html>")


SUBJECTS = [
    "Q{q} budget review", "Deploy window for {p}", "Vendor contract — {a}",
    "Headcount plan FY{y}", "Incident postmortem {n}", "Offsite logistics",
    "Renewal for {a}", "Design review: {p}", "Policy update — expenses",
    "Weekly status {p}", "Invoice query {a}", "Interview debrief",
]


def insert_message(gmail, retry, raw: bytes, labels: list[str]):
    """One seeded message into a mailbox, by the cheapest route Google accepts.

    The message goes up as its own bytes (message/rfc822), not as base64 inside JSON: a third fewer bytes on a
    line whose upload is the limit (0.9 MB/s on the box, 16 Nov 2026). The engine does the same above 5 MB.
    googleapiclient's non-resumable multipart upload cannot carry a message with non-ASCII bytes ("'ascii'
    codec can't encode", seen live 17 Nov on the first raw-upload seed): such a message goes up as before,
    base64 inside the JSON body. Only the plain-ASCII ones save the third."""
    if not raw.isascii():
        return retry(lambda: gmail.users().messages().insert(
            userId="me",
            body={"raw": base64.urlsafe_b64encode(raw).decode(), "labelIds": labels},
            internalDateSource="dateHeader",
        ).execute())()
    return retry(lambda: gmail.users().messages().insert(
        userId="me",
        body={"labelIds": labels},
        media_body=_media(raw, "message/rfc822"),
        internalDateSource="dateHeader",
    ).execute())()


def seed_gmail(gmail, settings: Settings, user: str, peers: list[str],
               external: str, count: int, drive_items: dict | None = None) -> dict:
    """Seed a mailbox with mail from the other four users, in every state."""
    retry = _retry_factory(settings)
    rng = random.Random(stable_seed(user))
    m = {"messages": 0, "unread": 0, "starred": 0, "in_spam": 0, "in_trash": 0,
         "with_attachment": 0, "labels": [], "thread_size": 3,
         "with_drive_link": 0}
    # Real ids from this user's own Drive corpus, seeded moments ago by the
    # CorpusBuilder -- so the links resolve to files the migration will
    # actually copy, and the rewrite can be checked end to end.
    linkable = [v for v in (drive_items or {}).values() if isinstance(v, str)]

    def make_label(name):
        return retry(lambda: gmail.users().labels().create(
            userId="me",
            body={"name": name, "labelListVisibility": "labelShow",
                  "messageListVisibility": "show"},
        ).execute())()

    def insert(raw: bytes, labels: list[str]):
        return insert_message(gmail, retry, raw, labels)

    # Look the labels up before creating any, exactly as seed_contacts does
    # for its contact groups -- and for a consequence that is much worse
    # than the duplicate-warning noise it also removes.
    #
    # Create-only meant every label 409'd ("Label name exists or conflicts")
    # on a tenant that had been seeded before, leaving label_ids EMPTY. That
    # makes user_labels empty, so the `rng.random() < 0.25 and user_labels`
    # branch below never fires and not one message gets a nested label. A
    # re-seeded tenant therefore produced a corpus with zero nested-label
    # assignments -- silently, since each user still reported "done" -- and
    # nested labels are precisely what the migration's own label handling
    # exists to move. Confirmed live: ~1,200 warning lines across 201 users,
    # and a corpus that could not exercise the feature it was seeded for.
    def existing_labels() -> dict:
        resp = retry(lambda: gmail.users().labels().list(userId="me").execute())()
        return {lb["name"]: lb["id"] for lb in resp.get("labels", []) if lb.get("name")}

    try:
        found = existing_labels()
    except Exception as exc:  # noqa: BLE001 - fall back to create-and-report
        print(f"  ! could not list existing labels ({exc}); creating blind")
        found = {}

    label_ids = {}
    for name in SEED_LABELS:
        if name in found:
            label_ids[name] = found[name]
            m["labels"].append(name)
            continue
        try:
            label_ids[name] = make_label(name)["id"]
            m["labels"].append(name)
        except Exception as exc:  # noqa: BLE001
            print(f"  ! label {name}: {exc}")

    user_labels = [v for k, v in label_ids.items() if "/" in k]

    plans = []
    for i in range(count):
        sender = rng.choice(peers + [external])
        subj = rng.choice(SUBJECTS).format(
            q=rng.randint(1, 4), y=2023 + rng.randint(0, 2),
            p=rng.choice(["Apollo", "Borealis", "Cygnus", "Draco"]),
            a=rng.choice(["Acme Corp", "Globex", "Initech", "Umbrella"]),
            n=f"{rng.randint(100, 999)}",
        )
        labels = ["INBOX"]
        r = rng.random()
        if r < 0.30:
            labels.append("UNREAD")
        if r > 0.88:
            labels.append("STARRED")
        if rng.random() < 0.25 and user_labels:
            labels.append(rng.choice(user_labels))
        if rng.random() < 0.04:
            labels = ["SPAM"]
        elif rng.random() < 0.04:
            labels = ["TRASH"]
        elif rng.random() < 0.12:
            labels = ["SENT"]

        att = 2048 if rng.random() < 0.05 else 0
        # A fifth of the corpus links to a real file in this user's Drive --
        # the everyday case ("see the doc") that made link rot the most
        # common complaint after a tenant move.
        linked = linkable and not att and rng.random() < 0.2
        body = _linked_body(rng.choice(linkable), rng.randint(0, 3)) if linked else ""
        raw = _rfc822(subj, sender, user, rng.randint(1, 2000),
                      body=body,
                      cc=(_a_peer(rng, peers) if rng.random() < 0.3 else ""),
                      attachment_kb=att)
        plans.append((raw, labels, att, bool(linked)))

    mlock = threading.Lock()

    def _insert_one(pl) -> None:
        raw, labels, att, linked = pl
        try:
            insert(raw, labels)
        except Exception as exc:  # noqa: BLE001
            print(f"  ! message: {exc}")
            return
        with mlock:
            m["messages"] += 1
            m["unread"] += "UNREAD" in labels
            m["starred"] += "STARRED" in labels
            m["in_spam"] += "SPAM" in labels
            m["in_trash"] += "TRASH" in labels
            m["with_attachment"] += bool(att)
            m["with_drive_link"] += linked

    _run_parallel(plans, _insert_one, MAIL_CAL_WORKERS)

    # Two deterministic link-bearing messages, so verifying the rewrite never
    # depends on the rng having fired. The HTML one carries both hard cases
    # at once: an entity-encoded &amp;id= separator, and a quoted-printable
    # body whose soft line break lands inside the file id.
    # The oversized-attachment case, when one was seeded. Deterministic
    # like the two below: verifying it must not depend on the rng.
    big_id = (drive_items or {}).get("big_attachment")
    if big_id:
        raw = _rfc822("Design assets (too large to attach)",
                      _a_peer(rng, peers, external), user, 32,
                      body=_big_attachment_body(big_id),
                      msg_id=f"bigattach-{big_id}")
        try:
            insert(raw, ["INBOX"])
            m["messages"] += 1
            m["with_drive_link"] += 1
        except Exception as exc:      # noqa: BLE001
            print(f"  ! big-attachment message: {exc}")

    if linkable:
        for i, (subj, html) in enumerate([
                ("Linked doc for review", ""),
                ("Latest numbers (html)", _linked_html(linkable[0]))]):
            raw = _rfc822(subj, _a_peer(rng, peers, external), user, 30 - i,
                          body=_linked_body(linkable[0], 0) if not html else "",
                          # The file id, not just the index. This was
                          # deterministic per user, so every re-seed produced
                          # another message claiming to be the same one --
                          # and Message-ID is exactly what the engine's
                          # duplicate guard and DMS both dedupe on. Ten live
                          # copies of "Latest numbers (html)" were sitting on
                          # the target, each with its own ledger row, before
                          # anyone noticed. The file id changes every seed.
                          msg_id=f"drivelink-{i}-{linkable[0]}",
                          html=html)
            try:
                insert(raw, ["INBOX"])
                m["messages"] += 1
                m["with_drive_link"] += 1
            except Exception as exc:  # noqa: BLE001
                print(f"  ! drive-link message {i}: {exc}")

    # A deterministic three-message thread, so threading can be checked by hand.
    root_id = f"thread-root-{user.split('@')[0]}"
    for i, (subj, sender, reply_to) in enumerate([
        ("Q2 numbers", peers[0] if peers else external, ""),
        ("Re: Q2 numbers", user, root_id),
        ("Re: Q2 numbers", peers[0] if peers else external, root_id),
    ]):
        raw = _rfc822(subj, sender, user, 60 - i,
                      msg_id=root_id if i == 0 else f"{root_id}-{i}",
                      in_reply_to=reply_to)
        try:
            insert(raw, ["INBOX"])
            m["messages"] += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  ! thread message {i}: {exc}")

    return m


# ======================================================================
# Gmail — drafts
# ======================================================================
def seed_drafts(gmail, settings: Settings, user: str, peers: list[str],
                count: int = 4) -> dict:
    """
    Unsent drafts.

    Worth seeding because drafts live outside the ordinary message list --
    a migration that copies every message can still silently drop everything
    a user had half-written, and nobody notices until they go looking for it.
    """
    retry = _retry_factory(settings)
    rng = random.Random(stable_seed(user, 7))
    m = {"drafts": 0}
    subjects = ["Re: budget question (WIP)", "Draft — team update",
                "Notes for Monday", "Reply to vendor — needs review",
                "Half-finished handover doc"]
    for i in range(count):
        raw = _rfc822(rng.choice(subjects), user, _a_peer(rng, peers, user),
                      rng.randint(1, 400),
                      body="Still drafting this. Not sent yet.\n")
        try:
            retry(lambda r=raw: (gmail.users().drafts().create(
                userId="me",
                media_body=_media(r, "message/rfc822"),       # raw bytes, not base64 in JSON
            ) if r.isascii() else gmail.users().drafts().create(
                userId="me",
                body={"message": {"raw": base64.urlsafe_b64encode(r).decode()}},   # non-ASCII: see insert()
            )).execute())()
            m["drafts"] += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  ! draft {i}: {exc}")
    return m


# ======================================================================
# Gmail — settings (92b82a9 migrates these; nothing ever seeded them)
# ======================================================================
def seed_gmail_settings(gmail, settings: Settings, user: str,
                        peers: list[str]) -> dict:
    """Vacation, POP, IMAP, a forwarding address, and a delegate.

    gmail_engine.py migrates all four (`_migrate_vacation`,
    `_migrate_imap_pop`, `_migrate_forwarding`, `_migrate_delegates`) but
    the corpus never put anything on the source for those passes to find --
    coverage_audit.py reports them UNPROBED for exactly that reason.

    Each is independent and best-effort, like seed_groups: a tenant that
    has not granted gmail.settings.basic/sharing (`gmail` is None, from
    build_gmail_settings() below) must still finish the rest of the user's
    seed, and one setting failing must not take out the others.

    Auto-forwarding is deliberately NOT enabled here. Google requires the
    target to verify a forwarding address before mail actually follows it
    -- gmail_engine.py's own comment calls this the correct outcome, not a
    gap -- and there is no way to click that confirmation link
    programmatically. Creating the address still exercises the half of
    _migrate_forwarding that copies without needing verification.
    """
    m = {"vacation": 0, "pop": 0, "imap": 0, "forwarding_addresses": 0,
         "delegates": 0, "found_present": 0, "note": ""}
    if gmail is None:
        m["note"] = ("gmail.settings.basic/sharing not granted to the seed "
                     "service account -- skipped")
        return m
    retry = _retry_factory(settings)
    notes = []

    try:
        retry(lambda: gmail.users().settings().updateVacation(
            userId="me", body={
                "enableAutoReply": True,
                "responseSubject": "Out of office (seeded test data)",
                "responseBodyPlainText": "Away and back soon. Seeded by "
                                        "seed_sandbox.py for migration testing.",
            }).execute())()
        m["vacation"] = 1
    except Exception as exc:  # noqa: BLE001
        notes.append(f"vacation: {str(exc)[:80]}")

    try:
        retry(lambda: gmail.users().settings().updatePop(
            userId="me", body={"accessWindow": "allMail",
                               "disposition": "leaveInInbox"}).execute())()
        m["pop"] = 1
    except Exception as exc:  # noqa: BLE001
        notes.append(f"pop: {str(exc)[:80]}")

    try:
        retry(lambda: gmail.users().settings().updateImap(
            userId="me", body={"enabled": True}).execute())()
        m["imap"] = 1
    except Exception as exc:  # noqa: BLE001
        notes.append(f"imap: {str(exc)[:80]}")

    # Needs a real peer address: Google validates the syntax and the domain
    # even for a forwarding address that will sit unverified.
    fwd_to = peers[0] if peers else None
    if fwd_to:
        try:
            addresses = retry(lambda: gmail.users().settings().forwardingAddresses()
                               .list(userId="me").execute())().get("forwardingAddresses", [])
            if any((a.get("forwardingEmail") or "").lower() == fwd_to.lower() for a in addresses):
                m["found_present"] += 1
            else:
                retry(lambda: gmail.users().settings().forwardingAddresses()
                      .create(userId="me",
                              body={"forwardingEmail": fwd_to}).execute())()
                m["forwarding_addresses"] = 1
        except Exception as exc:  # noqa: BLE001
            notes.append(f"forwarding: {str(exc)[:80]}")

    # A delegate inside the same Workspace domain is accepted immediately --
    # unlike a personal Gmail delegate, which needs an invite clicked --
    # so this one setting is fully exercised, not just address-copied.
    delegate = peers[1] if len(peers) > 1 else (peers[0] if peers else None)
    if delegate:
        try:
            existing = retry(lambda: gmail.users().settings().delegates()
                             .list(userId="me").execute())().get("delegates", [])
            if any((d.get("delegateEmail") or "").lower() == delegate.lower() for d in existing):
                m["found_present"] += 1
            else:
                retry(lambda: gmail.users().settings().delegates().create(
                    userId="me", body={"delegateEmail": delegate}).execute())()
                m["delegates"] = 1
        except Exception as exc:  # noqa: BLE001
            notes.append(f"delegate: {str(exc)[:80]}")

    m["note"] = "; ".join(notes)
    return m


# ======================================================================
# Google Chat — SPACE-type rooms for the migrator to import
# ======================================================================
# Uses only 'SPACE' (group) rooms: Direct Messages are defined by their two
# participants rather than a display name, and recreating one as a named
# space silently changes what it is, so chat_engine.py deliberately skips
# them. Each seeded space is posted to as the impersonated user -- a single
# author, but enough to exercise the import-space path end to end.
#
# Needs chat.spaces/chat.messages on the source service account, plus the
# Chat service switched on for the org. Seeding is best-effort: an org that
# has not enabled Chat fails the first spaces.create, and seeding must not
# take the rest of the corpus down with it, so the failure is surfaced as a
# printed note while Drive/Gmail/Calendar continue.
CHAT_SEED_NAMES = ("team", "standup")


def _chat_names(local: str) -> list[str]:
    return [f"{local} {n}" for n in CHAT_SEED_NAMES]


def seed_chat(chat, settings: Settings, user: str, peers: list[str],
              external: str, local: str,
              drive_items: dict | None = None) -> dict:
    retry = _retry_factory(settings)
    m = {"spaces": 0, "messages": 0, "with_drive_link": 0, "note": ""}
    # "here's the doc" is most of what Chat is for, so a chat corpus with no
    # Drive links does not resemble the thing being migrated -- and nothing
    # rewrites Chat links yet, which is a finding this makes visible instead
    # of theoretical.
    linkable = [v for v in (drive_items or {}).values() if isinstance(v, str)]
    lines = [
        "Morning — where did that land?",
        "Shipped it. Track is on the keyclients note.",
        "Raising this with the platform team today.",
        f"Can we pull in {peers[0] if peers else 'the team'} on Monday?",
        "Closing. Thanks everyone.",
        f"Tagging {external} on the contract.",
        "Reviewed at standup — looks good to go.",
    ]
    if linkable:
        lines.insert(1, f"Doc is here: {_drive_link(linkable[0], 0)}")
        lines.append(f"Folder for this: {_drive_link(linkable[-1], 3)}")
    try:
        existing_spaces = {
            (row.get("displayName") or ""): row["name"]
            for row in retry(lambda: chat.spaces().list(pageSize=100).execute())().get("spaces", [])
            if row.get("displayName") and row.get("name")
        }
        for name in _chat_names(local):
            space = existing_spaces.get(name)
            if space is None:
                created = retry(lambda n=name: chat.spaces().create(
                    body={"spaceType": "SPACE", "displayName": n}
                ).execute())()
                space = created["name"]
                existing_spaces[name] = space
                m["spaces"] += 1
            existing_messages = retry(lambda s=space: chat.spaces().messages()
                                       .list(parent=s).execute())().get("messages", [])
            have_text = {row.get("text") for row in existing_messages}
            # Five without links, six with -- so a corpus seeded before
            # Drive existed keeps the count it always had.
            for text in lines[:6 if linkable else 5]:
                if text in have_text:
                    continue
                body = {"text": text}
                retry(lambda s=space, b=body: chat.spaces().messages()
                      .create(parent=s, body=b).execute())()
                m["messages"] += 1
                m["with_drive_link"] += "google.com" in text
                have_text.add(text)
    except Exception as exc:  # noqa: BLE001
        m["note"] = f"chat failed (Chat switched on? scopes granted?): {exc}"
        print(f"  ! chat for {user}: {exc}")
    return m


def reset_chat(chat, settings: Settings, local: str) -> int:
    """Delete only the SPACE rooms this seeder created for this user.

    Matched by display name (the same rule that makes reset_drive delete
    only the MIGRATION-TEST tree), so real spaces are left untouched."""
    retry = _retry_factory(settings)
    wanted = set(_chat_names(local))
    deleted = 0
    failures: list[str] = []
    token = None
    while True:
        try:
            resp = retry(lambda t=token: chat.spaces().list(
                pageSize=100, pageToken=t).execute())()
        except Exception as exc:  # noqa: BLE001
            # The other half of the same silence. Fixing only the delete
            # left "0 chat spaces" still covering a failed LIST -- and the
            # first run after that fix reported zero deletes AND zero
            # delete-failures for a tenant with 200 spaces standing, which
            # is exactly the shape this branch produces. A reset that could
            # not look must not read as a reset that found nothing.
            print(f"    ! chat: could not list spaces ({str(exc)[:140]})",
                  file=sys.stderr, flush=True)
            return deleted
        for sp in resp.get("spaces", []):
            if (sp.get("displayName") or "") in wanted:
                try:
                    retry(lambda n=sp["name"]: chat.spaces().delete(
                        name=n).execute())()
                    deleted += 1
                except Exception as exc:  # noqa: BLE001
                    # Counted and reported, not swallowed. This except hid a
                    # missing scope for the life of the seeder: every delete
                    # 403'd, `deleted` stayed 0, and "0 chat spaces" printed
                    # identically for success, a failed list and a failed
                    # delete -- so a reset that cleaned nothing looked like a
                    # tenant that had nothing to clean.
                    failures.append(str(exc)[:160])
        token = resp.get("nextPageToken")
        if not token:
            break
    if failures:
        print(f"    ! chat: {len(failures)} space(s) matched but could not be "
              f"deleted, first: {failures[0]}", file=sys.stderr, flush=True)
    return deleted


# ======================================================================
# Contacts / Tasks — realistic coverage for contacts_engine.py / tasks_engine.py
#
# Neither existed in the seeder before these engines did. Each is written the
# same way seed_chat() is: wrapped in a single try/except that records a note
# and returns rather than raising, because contacts.write/tasks scopes are
# typically granted on a different schedule than drive/gmail/calendar/chat --
# verified live: the SEED_SCOPES credential mints today, a separate
# contacts+tasks-only credential does not yet. One user's missing grant must
# not abort the whole seeding run for every other user.
# ======================================================================
_CONTACT_GROUP_NAMES = ("Clients", "Vendors")

# Marks every seeded contact so reset_contacts() deletes only what this
# script created -- the same discipline reset_drive()/reset_chat() already
# follow via a name match, done here through a custom People field since
# contacts have no free-text "owner" concept to match on.
_SEED_MARKER = {"key": "seed_sandbox", "value": "true"}


def seed_groups(directory, settings: Settings, users: list[str],
                external: str, prefix: str = "", shapes: list | None = None) -> dict:
    """Create the tenant's groups, their members, and one nested group. `shapes` (a list of (local, name, members, role)
    like `plan` below) replaces the four standard groups: the profile seeder's department groups.

    Tenant-level, not per-user: a group belongs to the domain, so this runs
    once per seed rather than inside seed_one_user().

    Why the corpus needs these at all
    ---------------------------------
    A tenant's groups ARE its permission model. Every Drive share that names
    a group rather than a person, every SSO assignment targeting one, every
    distribution list. Without them the corpus could not produce a single
    group-typed ACL, so the whole group-sharing path had no test data --
    and groups_engine.py could not be exercised end to end at all. The
    scope bug that made it unrunnable (write scope requested at runtime,
    advertised in no DWD line) survived precisely because nothing here ever
    tried to create one.

    The nested group is deliberate: groups_engine remaps a member that is
    itself a group by localpart rather than through the identity map, which
    holds people. That branch had no data either.
    """
    m = {"groups": 0, "members": 0, "nested": 0, "member_failures": 0,
         "member_notes": [], "note": ""}
    if not users:
        return m
    dom = settings.source_domain
    # Shapes worth having, not just count: a wide all-hands, a small team
    # with an owner and a manager, one carrying an external member, and one
    # that contains another group.
    plan = shapes or [
        (f"{prefix}all-staff", "All Staff", users, "MEMBER"),
        (f"{prefix}engineering", "Engineering", users[:max(1, len(users) // 3)], "MEMBER"),
        (f"{prefix}leads", "Leads", users[:2], "OWNER"),
        (f"{prefix}partners", "Partners", users[:1] + [external], "MEMBER"),
    ]
    made: dict[str, str] = {}
    for local, name, members, role in plan:
        email = f"{local}@{dom}"
        try:
            directory.groups().insert(body={
                "email": email, "name": name,
                "description": f"Seeded by seed_sandbox.py -- {name}",
            }).execute()
            made[local] = email
            m["groups"] += 1
        except Exception as exc:  # noqa: BLE001
            if "duplicate" in str(exc).lower() or status_of(exc) == 409:
                made[local] = email          # already there; still fill it
            else:
                m["note"] = f"group {email}: {str(exc)[:110]}"
                continue
        for i, member in enumerate(members):
            body = {"email": member,
                    # A mix, so a migration that flattens roles is visible.
                    "role": role if i == 0 else "MEMBER"}
            # A group is not immediately usable after groups().insert:
            # members().insert against a just-created group returns 404
            # until it propagates. Live, that left `leads` and `partners`
            # -- the third and fourth created, with no work between
            # creation and their first member -- with zero members each,
            # while all-staff and engineering filled normally.
            #
            # The first version swallowed every exception, so four silent
            # failures in engineering and two empty groups looked like a
            # clean seed. Failures are counted and the reasons kept now:
            # a member that does not arrive is a permission that will not
            # migrate, which is the whole point of seeding these.
            for attempt in range(4):
                try:
                    directory.members().insert(groupKey=email,
                                               body=body).execute()
                    m["members"] += 1
                    break
                except Exception as exc:  # noqa: BLE001
                    text = str(exc)
                    if "duplicate" in text.lower() or status_of(exc) == 409:
                        break                    # already a member
                    if attempt == 3:
                        m["member_failures"] += 1
                        if len(m["member_notes"]) < 5:
                            m["member_notes"].append(
                                f"{member} -> {email}: {text[:90]}")
                    else:
                        time.sleep(2 * (attempt + 1))

    # One group inside another. groups_engine remaps a GROUP member by
    # localpart, because the identity map holds people -- untested until
    # something seeded one.
    if f"{prefix}leads" in made and f"{prefix}all-staff" in made:
        try:
            directory.members().insert(
                groupKey=made[f"{prefix}all-staff"],
                body={"email": made[f"{prefix}leads"], "role": "MEMBER"}).execute()
            m["nested"] += 1
        except Exception as exc:  # noqa: BLE001
            m["member_notes"].append(f"nested leads -> all-staff: {str(exc)[:90]}")
    return m


def seed_contacts(people, settings: Settings, user: str, peers: list[str],
                  external: str, count: int = 25, *, idempotent: bool = False) -> dict:
    retry = _retry_factory(settings)
    m = {"contacts": 0, "groups": 0, "found_present": 0, "failed": 0, "note": ""}
    first_names = ("Priya", "Jordan", "Wei", "Fatima", "Sam", "Elena", "Kwame",
                  "Noor", "Diego", "Aisling", "Ravi", "Chloe")
    last_names = ("Nakamura", "Silva", "Okafor", "Kowalski", "Haddad",
                  "Lindqvist", "Reyes", "Achebe", "Bianchi", "Petrov")
    domains = [external, "partner-co.example", "vendor-services.example"]
    # A create-then-rescue-on-409 shape would work too, but a re-seed against
    # an already-seeded tenant hits this on *every* user -- checking first
    # means a normal re-run never even produces the conflict, rather than
    # producing and then swallowing it 201 times.
    def get_or_create_group(name):
        resp = retry(lambda: people.contactGroups().list(
            pageSize=100).execute())()
        existing = next((g for g in resp.get("contactGroups", [])
                         if g.get("name") == name), None)
        if existing:
            return existing["resourceName"]
        created = retry(lambda n=name: people.contactGroups().create(
            body={"contactGroup": {"name": n}}).execute())()
        return created["resourceName"]

    try:
        group_ids = []
        for name in _CONTACT_GROUP_NAMES:
            group_ids.append(get_or_create_group(name))
            m["groups"] += 1

        existing_by_index = {}
        if idempotent:
            resp = retry(lambda: people.people().connections().list(
                resourceName="people/me", pageSize=1000,
                personFields="userDefined,memberships").execute())()
            for person in resp.get("connections", []):
                item = next((f.get("value") for f in person.get("userDefined", [])
                             if f.get("key") == "seed_sandbox_index"), None)
                if item and item.startswith(user.lower() + ":"):
                    existing_by_index[item.rsplit(":", 1)[-1]] = person

        rng = random.Random(stable_seed(user, 3))
        for i in range(count):
            item_marker = {"key": "seed_sandbox_index", "value": f"{user.lower()}:{i}"}
            existing = existing_by_index.get(str(i))
            group = group_ids[i % len(group_ids)]
            if existing:
                m["found_present"] += 1
                contact_memberships = {x.get("contactGroupMembership", {}).get("contactGroupResourceName")
                                       for x in existing.get("memberships", [])}
                fake_members = set(getattr(people, "group_members", {}).get(group, []))
                if group not in contact_memberships and existing.get("resourceName") not in fake_members:
                    retry(lambda rn=existing["resourceName"], g=group:
                          people.contactGroups().members().modify(
                              resourceName=g, body={"resourceNamesToAdd": [rn]}).execute())()
                continue
            given, family = rng.choice(first_names), rng.choice(last_names)
            email = f"{given.lower()}.{family.lower()}{i}@{rng.choice(domains)}"
            body = {
                "names": [{"givenName": given, "familyName": family}],
                "emailAddresses": [{"value": email}],
                "phoneNumbers": [{"value": f"+1-555-{rng.randint(100,999)}-"
                                          f"{rng.randint(1000,9999)}"}],
                "organizations": [{"name": rng.choice(
                    ["Acme Logistics", "Northwind Traders", "Globex", "Initech"])}],
                "userDefined": [_SEED_MARKER, item_marker] if idempotent else [_SEED_MARKER],
            }
            created = retry(lambda b=body: people.people().createContact(
                body=b).execute())()
            m["contacts"] += 1
            existing_by_index[str(i)] = created
            retry(lambda rn=created["resourceName"], g=group:
                 people.contactGroups().members().modify(
                     resourceName=g,
                     body={"resourceNamesToAdd": [rn]}).execute())()
    except Exception as exc:  # noqa: BLE001
        m["failed"] += 1
        m["note"] = f"contacts failed (People API enabled? scopes granted?): {exc}"
        print(f"  ! contacts for {user}: {exc}")
    return m


def reset_contacts(people, settings: Settings) -> int:
    """Delete only contacts carrying _SEED_MARKER, and the two groups this
    seeder creates -- never "every contact this user has"."""
    retry = _retry_factory(settings)
    deleted = 0
    try:
        token = None
        while True:
            resp = retry(lambda t=token: people.people().connections().list(
                resourceName="people/me", pageSize=200, pageToken=t,
                personFields="userDefined").execute())()
            for p in resp.get("connections", []):
                marked = any(
                    d.get("key") == _SEED_MARKER["key"]
                    and d.get("value") == _SEED_MARKER["value"]
                    for d in (p.get("userDefined") or []))
                if marked:
                    try:
                        retry(lambda rn=p["resourceName"]:
                             people.people().deleteContact(
                                 resourceName=rn).execute())()
                        deleted += 1
                    except Exception:  # noqa: BLE001
                        pass
            token = resp.get("nextPageToken")
            if not token:
                break
        for name in _CONTACT_GROUP_NAMES:
            resp = retry(lambda: people.contactGroups().list(
                pageSize=100).execute())()
            for g in resp.get("contactGroups", []):
                if g.get("name") == name:
                    try:
                        retry(lambda rn=g["resourceName"]:
                             people.contactGroups().delete(
                                 resourceName=rn, deleteContacts=False).execute())()
                    except Exception:  # noqa: BLE001
                        pass
    except Exception:  # noqa: BLE001
        pass
    return deleted


_TASK_LIST_NAME = "MIGRATION-TEST Tasks"


def seed_tasks(tasks, settings: Settings, count: int = 20, *, idempotent: bool = False) -> dict:
    retry = _retry_factory(settings)
    m = {"lists": 0, "tasks": 0, "found_present": 0, "failed": 0, "note": ""}
    verbs = ("Follow up on", "Review", "Draft", "Approve", "Schedule",
            "Close out", "Escalate", "File")
    subjects = ("the Q3 budget", "vendor contract", "onboarding checklist",
               "security review", "the migration runbook", "client renewal",
               "the roadmap doc", "expense report")
    try:
        list_id = None
        existing_task_markers = set()
        if idempotent:
            existing_lists = retry(lambda: tasks.tasklists().list(maxResults=100).execute())().get("items", [])
            list_id = next((x["id"] for x in existing_lists if x.get("title") == _TASK_LIST_NAME), None)
            if list_id:
                token = None
                while True:
                    resp = retry(lambda t=token, lid=list_id: tasks.tasks().list(
                        tasklist=lid, maxResults=100, pageToken=t, showCompleted=True).execute())()
                    for task in resp.get("items", []):
                        match = re.search(r"\[seed_sandbox_profile_task:(\d+)\]", task.get("notes", ""))
                        if match:
                            existing_task_markers.add(int(match.group(1)))
                    token = resp.get("nextPageToken")
                    if not token:
                        break
        if list_id is None:
            created = retry(lambda: tasks.tasklists().insert(
                body={"title": _TASK_LIST_NAME}).execute())()
            list_id = created["id"]
            m["lists"] += 1
        rng = random.Random(count)
        for i in range(count):
            if idempotent and i in existing_task_markers:
                m["found_present"] += 1
                continue
            body = {
                "title": f"{rng.choice(verbs)} {rng.choice(subjects)}",
                "notes": (f"Seeded test data. [seed_sandbox_profile_task:{i}]" if idempotent
                          else "Seeded test data."),
            }
            if i % 3 == 0:
                body["status"] = "completed"
            if i % 4 == 0:
                body["due"] = _iso(rng.randint(1, 30))
            retry(lambda b=body, lid=list_id: tasks.tasks().insert(
                tasklist=lid, body=b).execute())()
            m["tasks"] += 1
    except Exception as exc:  # noqa: BLE001
        m["failed"] += 1
        m["note"] = f"tasks failed (Tasks API enabled? scopes granted?): {exc}"
        print(f"  ! tasks: {exc}")
    return m


def reset_tasks(tasks, settings: Settings) -> int:
    """Delete only the task list this seeder creates, by name -- deleting a
    list deletes its tasks with it, so there is nothing else to clean up."""
    retry = _retry_factory(settings)
    deleted = 0
    try:
        resp = retry(lambda: tasks.tasklists().list(maxResults=100).execute())()
        for tl in resp.get("items", []):
            if tl.get("title") == _TASK_LIST_NAME:
                try:
                    retry(lambda i=tl["id"]: tasks.tasklists().delete(
                        tasklist=i).execute())()
                    deleted += 1
                except Exception:  # noqa: BLE001
                    pass
    except Exception:  # noqa: BLE001
        pass
    return deleted


# ======================================================================
# Calendar — meetings across the org
# ======================================================================
def seed_calendar(cal, settings: Settings, user: str, peers: list[str],
                  external: str, count: int,
                  drive_items: dict | None = None, *, idempotent: bool = False) -> dict:
    """Seed events using import (not insert), so seeding is itself silent."""
    retry = _retry_factory(settings)
    rng = random.Random(stable_seed(user, 5))
    m = {"events": 0, "recurring": 0, "with_external": 0, "all_day": 0,
         "with_drive_link": 0, "with_attachment": 0, "failed": 0, "skipped": 0}
    existing_uids: set[str] = set()
    if idempotent:
        token = None
        while True:
            resp = retry(lambda t=token: cal.events().list(
                calendarId="primary", maxResults=2500, pageToken=t,
                singleEvents=False, showDeleted=True,
                fields="nextPageToken,items(iCalUID)").execute())()
            existing_uids.update(e["iCalUID"] for e in resp.get("items", []) if e.get("iCalUID"))
            token = resp.get("nextPageToken")
            if not token:
                break
    uid_lock = threading.Lock()
    # A meeting whose description says "agenda is in <drive link>" rots
    # exactly like the same link in an email, and until recently nothing
    # rewrote it. Without seeded examples the calendar repair had nothing to
    # act on: 482 events checked, 0 needing repair, on a tenant riddled with
    # link rot everywhere else.
    linkable = [v for v in (drive_items or {}).values() if isinstance(v, str)]

    def imp(body):
        uid = body.get("iCalUID")
        if idempotent and uid:
            with uid_lock:
                if uid in existing_uids:
                    m["skipped"] += 1
                    return False
        result = retry(lambda: cal.events().import_(
            calendarId="primary", body=body, conferenceDataVersion=0
        ).execute())()
        if idempotent and uid:
            with uid_lock:
                existing_uids.add(uid)
        return bool(result)

    def window(days_ago: int, hour: int):
        d = (datetime.now(timezone.utc) - timedelta(days=days_ago)).replace(
            hour=hour, minute=0, second=0, microsecond=0
        )
        return (d.strftime("%Y-%m-%dT%H:%M:%SZ"),
                (d + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))

    titles = ["Weekly sync", "Design review", "Budget check-in", "1:1",
              "Sprint planning", "Customer call", "Retro", "All-hands prep"]

    plans = []
    for i in range(count):
        days = rng.randint(1, 700)
        start, end = window(days, rng.randint(8, 17))
        attendees = [{"email": p, "responseStatus": rng.choice(
            ["accepted", "tentative", "declined", "needsAction"])}
            for p in (rng.sample(peers, rng.randint(1, min(3, len(peers))))
                      if peers else [external])]
        has_ext = rng.random() < 0.15
        if has_ext:
            attendees.append({"email": external, "responseStatus": "tentative"})

        # A fifth carry a Drive link in the description, matching the rate
        # seed_gmail uses -- the everyday "agenda doc is here" invite.
        linked = linkable and rng.random() < 0.2
        desc = "Seeded by seed_sandbox.py"
        if linked:
            desc = (f"Agenda: {_drive_link(rng.choice(linkable), rng.randint(0, 3))}"
                    f"\r\n\r\nSeeded by seed_sandbox.py")
        body = {
            "iCalUID": f"seed-{user.split('@')[0]}-{i}@seed.test",
            "summary": f"{rng.choice(titles)} #{i+1}",
            "description": desc,
            "location": f"Room {rng.randint(1, 9)}{rng.choice('ABC')}",
            "start": {"dateTime": start, "timeZone": "UTC"},
            "end": {"dateTime": end, "timeZone": "UTC"},
            "organizer": {"email": user, "self": True},
            "attendees": attendees,
            "reminders": {"useDefault": True},
        }
        if rng.random() < 0.12:
            body["recurrence"] = ["RRULE:FREQ=WEEKLY;BYDAY=MO;COUNT=12"]
            m["recurring"] += 1
        # A real Drive attachment on some events. calendar_engine maps the
        # fileId, and it was dropping any file the attendee did not own --
        # a bug nothing could see without seeded attachments.
        attached = linkable and rng.random() < 0.1
        if attached:
            fid = rng.choice(linkable)
            body["attachments"] = [{
                "fileId": fid,
                "fileUrl": _drive_link(fid, 0),
                "title": "Agenda",
            }]
        plans.append((i, body, has_ext, bool(linked), bool(attached)))

    mlock = threading.Lock()

    def _import_one(pl) -> None:
        idx, body, ext_flag, link_flag, att_flag = pl
        try:
            if not imp(body):
                return
        except Exception as exc:  # noqa: BLE001
            print(f"  ! event {idx}: {exc}")
            with mlock:
                m["failed"] += 1
            return
        with mlock:
            m["events"] += 1
            m["with_external"] += ext_flag
            m["with_drive_link"] += link_flag
            m["with_attachment"] += att_flag

    _run_parallel(plans, _import_one, MAIL_CAL_WORKERS)

    # One recurring series with a stable UID, for the hand-edited exception.
    start, end = window(30, 10)
    try:
        if imp({
            "iCalUID": f"weekly-team-sync-{user.split('@')[0]}@seed.test",
            "summary": "Weekly team sync",
            "start": {"dateTime": start, "timeZone": "UTC"},
            "end": {"dateTime": end, "timeZone": "UTC"},
            "organizer": {"email": user, "self": True},
            "attendees": [{"email": p, "responseStatus": "accepted"}
                          for p in peers],
            "recurrence": ["RRULE:FREQ=WEEKLY;BYDAY=MO;COUNT=20"],
        }):
            m["events"] += 1
            m["recurring"] += 1
    except Exception as exc:  # noqa: BLE001
        print(f"  ! weekly series: {exc}")
        m["failed"] += 1

    day = (datetime.now(timezone.utc) - timedelta(days=45)).strftime("%Y-%m-%d")
    nxt = (datetime.now(timezone.utc) - timedelta(days=44)).strftime("%Y-%m-%d")
    try:
        if imp({
            "iCalUID": f"offsite-{user.split('@')[0]}@seed.test",
            "summary": "All-day offsite",
            "start": {"date": day}, "end": {"date": nxt},
            "organizer": {"email": user, "self": True},
        }):
            m["events"] += 1
            m["all_day"] += 1
    except Exception as exc:  # noqa: BLE001
        print(f"  ! all-day event: {exc}")
        m["failed"] += 1

    return m


# ======================================================================
# Calendar — secondary calendars
# ======================================================================
def seed_secondary_calendars(cal, settings: Settings, user: str,
                             peers: list[str], count: int = 2) -> dict:
    """
    Calendars beyond 'primary'.

    Note the attendee trick: importing into a secondary calendar is refused
    unless that calendar is the organizer or an attendee ("The owner of the
    calendar must either be the organizer or an attendee"). Adding it as an
    attendee satisfies Google while leaving the real organizer intact --
    making it the organizer instead also works, but rewrites who owned the
    meeting, which is exactly the fidelity loss this corpus exists to catch.
    """
    retry = _retry_factory(settings)
    m = {"calendars": 0, "calendar_events": 0, "failed": 0, "skipped": 0}
    names = ["Team Roadmap", "On-Call Rota", "Recruiting Pipeline",
             "Release Schedule", "Budget Reviews"]
    listed = retry(lambda: cal.calendarList().list(maxResults=250).execute())().get("items", [])
    existing_calendars = {c.get("summary"): c["id"] for c in listed
                          if c.get("summary") and c.get("id") != "primary"}

    picked = _calendar_names(user, count, names)
    for i in range(count):
        # Restart-safe per-calendar randomness: skips on a resumed pass must
        # not change the later calendar names or event UIDs.
        rng = random.Random(stable_seed(user, 13 + i))
        rng.choice(names)      # the draw _calendar_names made: later draws (peers, events) stay as they were
        name = f"{picked[i]} ({user.split('@')[0]})"
        try:
            cal_id = existing_calendars.get(name)
            if cal_id is None:
                cal_id = retry(lambda n=name: cal.calendars().insert(
                    body={"summary": n, "timeZone": "UTC"},
                ).execute())()["id"]
                existing_calendars[name] = cal_id
                m["calendars"] += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  ! secondary calendar {i}: {exc}")
            continue

        # A sharing rule, so calendar-ACL translation has something to chew on.
        try:
            acl_rows = retry(lambda c=cal_id: cal.acl().list(calendarId=c).execute())().get("items", [])
            peer = _a_peer(rng, peers, user)
            if not any((row.get("scope") or {}).get("value", "").lower() == peer.lower()
                       for row in acl_rows):
                retry(lambda c=cal_id, p=peer: cal.acl().insert(
                    calendarId=c, sendNotifications=False,
                    body={"scope": {"type": "user", "value": p}, "role": "reader"},
                ).execute())()
        except Exception:  # noqa: BLE001
            pass

        existing_uids: set[str] = set()
        token = None
        while True:
            resp = retry(lambda t=token, c=cal_id: cal.events().list(
                calendarId=c, maxResults=2500, pageToken=t, singleEvents=False,
                showDeleted=True, fields="nextPageToken,items(iCalUID)").execute())()
            existing_uids.update(e["iCalUID"] for e in resp.get("items", []) if e.get("iCalUID"))
            token = resp.get("nextPageToken")
            if not token:
                break
        for j in range(3):
            uid = f"sec-{user.split('@')[0]}-{i}-{j}@seed.test"
            if uid in existing_uids:
                m["skipped"] += 1
                continue
            days = rng.randint(1, 500)
            start, end = _cal_window(days, rng.randint(9, 16))
            try:
                retry(lambda c=cal_id, jj=j, st=start, en=end: cal.events().import_(
                    calendarId=c, conferenceDataVersion=0,
                    body={
                        "iCalUID": f"sec-{user.split('@')[0]}-{i}-{jj}@seed.test",
                        "summary": f"{name} item {jj+1}",
                        "start": {"dateTime": st, "timeZone": "UTC"},
                        "end": {"dateTime": en, "timeZone": "UTC"},
                        "organizer": {"email": user},
                        # required, see docstring
                        "attendees": [{"email": c, "responseStatus": "accepted"}],
                    },
                ).execute())()
                m["calendar_events"] += 1
                existing_uids.add(uid)
            except Exception as exc:  # noqa: BLE001
                print(f"  ! secondary event {i}/{j}: {exc}")
                m["failed"] += 1
    return m


def _cal_window(days_ago: int, hour: int):
    d = (datetime.now(timezone.utc) - timedelta(days=days_ago)).replace(
        hour=hour, minute=0, second=0, microsecond=0)
    return (d.strftime("%Y-%m-%dT%H:%M:%SZ"),
            (d + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))


# ======================================================================
# Reset
# ======================================================================
def reset_groups(directory, settings: Settings, prefix: str = "") -> int:
    """Delete the groups this seeder created.

    A wipe that leaves them behind is not a wipe. They are the newest thing
    the corpus makes and were simply not here when reset was written -- so
    the first --reset after --groups left four groups and their entire
    membership standing on a tenant reported as emptied, and the next seed
    stacked its members on top of them.

    Only the ones this seeder makes, matched by name against the same plan
    seed_groups uses. A tenant's own distribution lists are not this tool's
    to delete, and "delete every group in the domain" is a command nobody
    should be one typo away from.
    """
    made = {f"{prefix}{n}@{settings.source_domain}"
            for n in ("all-staff", "engineering", "leads", "partners")}
    gone = 0
    try:
        resp = directory.groups().list(customer="my_customer",
                                       maxResults=200).execute()
    except Exception as exc:  # noqa: BLE001
        print(f"  ! groups: could not list ({str(exc)[:90]})")
        return 0
    for g in resp.get("groups", []):
        email = (g.get("email") or "").lower()
        if email not in made:
            continue
        try:
            directory.groups().delete(groupKey=email).execute()
            gone += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  ! group {email}: {str(exc)[:90]}")
    return gone


def reset_drive(drive, settings: Settings) -> int:
    """
    Delete the seeded corpus -- and only that.

    Deliberately NOT "everything this user owns". A tenant nominally set aside
    for testing can still hold real content (an admin account reused as a test
    user, a folder someone actually cares about), and a reset that takes it
    out is unrecoverable. Everything the seeder creates lives under a
    MIGRATION-TEST root, so removing those roots removes exactly the corpus
    and nothing else.
    """
    retry = _retry_factory(settings, limiter=_seed_drive_limiter(settings))
    deleted = 0
    while True:
        resp = retry(lambda: drive.files().list(
            q=("'root' in parents and 'me' in owners and trashed = false "
               "and name = 'MIGRATION-TEST'"),
            pageSize=100, fields="files(id,name)", spaces="drive",
        ).execute())()
        roots = resp.get("files", [])
        if not roots:
            break
        for f in roots:
            try:
                retry(lambda fid=f["id"]: drive.files().delete(
                    fileId=fid, supportsAllDrives=True).execute())()
                deleted += 1
            except Exception:  # noqa: BLE001
                pass
    return deleted


def reset_gmail(gmail, settings: Settings, _purge_client=None) -> int:
    """
    Trash only the mail this seeder inserted.

    Every seeded message carries a Message-ID ending in `@seed.test`, so the
    seeded set is identifiable without guessing. Real mail in the mailbox is
    left alone -- the previous behaviour (batchDelete over the entire
    mailbox) would empty an account that happened to have any.

    Purges when GMAIL_PURGE_SCOPE is granted, and trashes when it is not.

    trash() alone was the old behaviour, because permanent deletion needs
    the full https://mail.google.com/ scope while the seeder asks only for
    gmail.modify. Gmail purges Trash after 30 days -- but a "wiped" tenant
    keeps every message for those 30 days, and the migrator lists with
    includeSpamTrash=True and preserves the TRASH label deliberately. So a
    migration run against a freshly reset tenant would faithfully copy the
    corpus the reset was meant to remove.

    Measured on this tenant: users the reset had emptied and the reseed had
    not yet reached held INBOX=2, TRASH=1444. getProfile reported 2, because
    messagesTotal excludes Trash -- which is how the reset was verified as
    working in the first place.
    """
    retry = _retry_factory(settings)
    purge = _purge_client
    seeded_ids: list[str] = []
    deleted = 0
    token = None
    while True:
        # -in:trash, because this function's idea of "deleted" is trash():
        # a message already in Trash is already in the state being asked
        # for. Without it every reset re-lists everything the PREVIOUS
        # reset trashed and pays a messages.get() per item to read a header
        # it will then act on by trashing something already trashed -- so
        # each successive reset is slower than the last. Measured here: a
        # 201-user reset on a tenant with ~600k previously-trashed messages
        # completed no user at all in nineteen minutes.
        #
        # includeSpamTrash stays: seeded mail that landed in Spam still has
        # to be found, and the q filter excludes only the trash half.
        # With a purge client the Trash is purged too: a copy left there is revived by Google's import and by the
        # engine's own Message-ID lookups (P3.5, 19 Nov 2026: 705 messages ended with two live copies).
        resp = retry(lambda t=token: gmail.users().messages().list(
            userId="me", maxResults=500, pageToken=t, q="" if purge is not None else "-in:trash",
            includeSpamTrash=True).execute())()
        msgs = resp.get("messages", [])
        for m in msgs:
            try:
                meta = retry(lambda mid=m["id"]: gmail.users().messages().get(
                    userId="me", id=mid, format="metadata",
                    metadataHeaders=["Message-ID"]).execute())()
                headers = {h["name"].lower(): h["value"]
                          for h in (meta.get("payload") or {}).get("headers", [])}
                if "@seed.test" not in headers.get("message-id", ""):
                    continue
                if purge is not None:
                    seeded_ids.append(m["id"])
                else:
                    retry(lambda mid=m["id"]: gmail.users().messages().trash(
                        userId="me", id=mid).execute())()
                deleted += 1
            except Exception:  # noqa: BLE001
                pass
        token = resp.get("nextPageToken")
        if not token:
            break

    # One batchDelete per 1,000 rather than a call per message: a full
    # corpus is ~1,450 messages a user and 200 users, so per-message
    # deletion would be 290,000 round trips where this is 400.
    #
    # Still only the ids collected above, every one of which carried an
    # @seed.test Message-ID. batchDelete is irreversible and unfiltered --
    # it deletes exactly what it is handed -- so what it is handed has to be
    # the identified set, never a query.
    if purge is not None and seeded_ids:
        for i in range(0, len(seeded_ids), 1000):
            chunk = seeded_ids[i:i + 1000]
            try:
                retry(lambda c=chunk: purge.users().messages().batchDelete(
                    userId="me", body={"ids": c}).execute())()
            except Exception:  # noqa: BLE001 - fall back rather than fail
                for mid in chunk:
                    try:
                        retry(lambda m=mid: gmail.users().messages().trash(
                            userId="me", id=m).execute())()
                    except Exception:  # noqa: BLE001
                        pass

    # Drafts are separate objects. Trashing a draft's underlying message does
    # not remove the draft, so without this they survive every reset and
    # accumulate -- a mailbox reset repeatedly was still holding 201 of them.
    token = None
    while True:
        try:
            resp = retry(lambda t=token: gmail.users().drafts().list(
                userId="me", maxResults=500, pageToken=t).execute())()
        except Exception:  # noqa: BLE001
            break
        for d in resp.get("drafts", []):
            try:
                retry(lambda did=d["id"]: gmail.users().drafts().delete(
                    userId="me", id=did).execute())()
                deleted += 1
            except Exception:  # noqa: BLE001
                pass
        token = resp.get("nextPageToken")
        if not token:
            break

    # Seeded labels, and only those -- deleting every user label would take
    # ones the account's owner created. Left behind they collide on the next
    # run with "Label name exists or conflicts", which is what every label
    # error in the previous reseed actually was.
    try:
        existing = retry(lambda: gmail.users().labels().list(
            userId="me").execute())()
        wanted = {n.lower() for n in SEED_LABELS}
        for lab in existing.get("labels", []):
            if lab.get("type") == "user" and lab.get("name", "").lower() in wanted:
                try:
                    retry(lambda lid=lab["id"]: gmail.users().labels().delete(
                        userId="me", id=lid).execute())()
                except Exception:  # noqa: BLE001
                    pass
    except Exception:  # noqa: BLE001
        pass

    return deleted


def reset_calendar(cal, settings: Settings) -> int:
    retry = _retry_factory(settings)
    deleted = 0

    # Secondary calendars first -- deleting the calendar takes its events
    # with it, and leaving them behind makes every re-seed accumulate more.
    try:
        for entry in retry(lambda: cal.calendarList().list(
                minAccessRole="owner").execute())().get("items", []):
            if entry.get("primary"):
                continue
            try:
                retry(lambda c=entry["id"]: cal.calendars().delete(
                    calendarId=c).execute())()
                deleted += 1
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass
    while True:
        resp = retry(lambda: cal.events().list(
            calendarId="primary", maxResults=2500, singleEvents=False
        ).execute())()
        items = resp.get("items", [])
        if not items:
            break
        for ev in items:
            # Same principle as Drive and Gmail: seeded events carry a
            # @seed.test iCalUID, so a real meeting in the calendar survives.
            if "seed.test" not in (ev.get("iCalUID") or ""):
                continue
            # A guest's copy belongs to its organizer's event: deleting it records the guest as DECLINED on the
            # organizer's copy, and the next migration of the guest then lands their copy cancelled (F-disk, 13 Dec
            # 2026: t10's reset declined it on p030@b.'s meeting). The organizer's own reset removes it.
            if (ev.get("organizer") or {}).get("self") is False:
                continue
            try:
                retry(lambda eid=ev["id"]: cal.events().delete(
                    calendarId="primary", eventId=eid, sendUpdates="none"
                ).execute())()
                deleted += 1
            except Exception:  # noqa: BLE001
                pass
        if len(items) < 2500:
            break
    return deleted


# ======================================================================
# Service construction
# ======================================================================
def _use_own_key(settings: Settings) -> None:
    """Seed with the seed key, never the migration's. Domain-wide delegation is one
    scope list per client ID: seeding with the migration's key needs write scopes on
    the key a migration reads the source with. A tenant with no seed key yet gets
    one first (separate_credentials: created, delegated exactly the seed set, and
    the migration's entry narrowed to exactly its own)."""
    cur = os.getenv("SEED_SA_KEY", "")
    src = settings.source_sa_key or ""
    if cur and os.path.abspath(cur) != os.path.abspath(src):
        return                                   # a key of its own, named explicitly
    if not os.path.isfile(src):
        return                                   # no real key on file: nothing to separate
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
    import separate_credentials as sc
    key = sc.seed_key_path(settings)
    if not key:
        print("This tenant has no seed key of its own yet: creating one, so seeding "
              "never needs write scopes on the key a migration uses ...", flush=True)
        rc = sc.separate(None, settings=settings)
        key = sc.seed_key_path(settings)
        if rc or not key:
            sys.exit(f"could not set up the seed key (separate_credentials exit {rc}); "
                     "nothing was seeded")
    os.environ["SEED_SA_KEY"] = key
    print(f"  seed key: {key}", flush=True)


def _resolve_key_path(settings: Settings) -> str:
    key = os.getenv("SEED_SA_KEY", settings.source_sa_key)
    if key and not os.path.isabs(key):
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        key = os.path.abspath(os.path.join(repo_root, key))
    return key


class _PerThreadService:
    """A googleapiclient service that resolves per calling thread.

    `httplib2.Http` is not thread-safe: sharing one across threads drives a
    single socket from several of them and corrupts glibc's heap -- SIGABRT,
    "free(): invalid next size (normal)", no Python traceback. Reproduced
    live here (29 users started, 0 finished, dead in 9s), and documented
    independently at drive_engine.py's `src` property, which solves it the
    same way: never capture a client, resolve one per access from a
    per-thread cache.

    A proxy rather than an API change so every existing call site --
    `drive.files()`, `gmail.users()`, and the corpus builder's `self.drive`
    -- keeps working untouched while becoming thread-safe.
    """

    __slots__ = ("_factory", "_local")

    def __init__(self, factory):
        self._factory = factory
        self._local = threading.local()

    def __getattr__(self, name):
        svc = getattr(self._local, "svc", None)
        if svc is None:
            # One build per thread, not per call: build() parses a discovery
            # document and opens a TLS connection, and reusing the client
            # within a thread is what keeps httplib2's connection pooling.
            svc = self._factory()
            self._local.svc = svc
        return getattr(svc, name)


def _subject(user: str) -> str:
    """Every client the seeder builds names its user here: another account's protected user
    (d-*@a., account 8's real users) is never seeded, reset, filled or trimmed, by anyone."""
    import domain_guard
    why = domain_guard.protected_subject(user)
    if why:
        raise PermissionError("REFUSING: " + why)
    return user


def _unprotected(emails) -> set:
    """A directory listing without protected users (--all-users, fit-to-licences, the default discovery)."""
    import domain_guard
    return {e for e in emails if not domain_guard.protected_subject(e)}


def _protected_reason(email: str) -> str:
    import domain_guard
    return domain_guard.protected_subject(email)


def build_services(settings: Settings, user: str):
    """Delegated clients with WRITE scopes against the sandbox source tenant."""
    import google_auth_httplib2
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    key = _resolve_key_path(settings)
    creds = service_account.Credentials.from_service_account_file(
        key, scopes=seed_scopes(settings)
    ).with_subject(_subject(user))

    def svc(api, version):
        http = google_auth_httplib2.AuthorizedHttp(
            creds, http=_http(300)
        )
        return build(api, version, http=http, cache_discovery=False)

    # Wrapped, not returned directly: these are handed to helpers that now
    # run their API calls on a pool. See _PerThreadService.
    return (_PerThreadService(lambda: svc("drive", "v3")),
            _PerThreadService(lambda: svc("gmail", "v1")),
            _PerThreadService(lambda: svc("calendar", "v3")))


def build_chat(settings: Settings, user: str):
    """A delegated Chat client with the seed scopes, for the sandbox source."""
    import google_auth_httplib2
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    creds = service_account.Credentials.from_service_account_file(
        _resolve_key_path(settings), scopes=seed_scopes(settings)
    ).with_subject(_subject(user))
    http = google_auth_httplib2.AuthorizedHttp(
        creds, http=_http(300)
    )
    return build("chat", "v1", http=http, cache_discovery=False)


def build_people_tasks(settings: Settings, user: str):
    """
    Delegated People/Tasks clients, with their own credentials object.

    Not appended to SEED_SCOPES -- same reasoning as build_reports() just
    above. contacts/tasks write scopes are typically granted later than
    drive/gmail/calendar/chat (verified live: the SEED_SCOPES credential
    mints fine today; a separate credential requesting only
    contacts+tasks fails with unauthorized_client because those two scopes
    are not yet authorised). Requesting them as part of the same combined
    scope-set as SEED_SCOPES would fail that ENTIRE token exchange the
    moment either is missing -- breaking drive/gmail/calendar/chat seeding
    too, not just contacts/tasks. A separate Credentials object confines the
    failure to exactly the two services that are not ready yet.
    """
    import google_auth_httplib2
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    from config import CONTACTS_WRITE_SCOPE, TASKS_WRITE_SCOPE

    creds = service_account.Credentials.from_service_account_file(
        _resolve_key_path(settings),
        scopes=[CONTACTS_WRITE_SCOPE, TASKS_WRITE_SCOPE],
    ).with_subject(_subject(user))

    def svc(api, version):
        http = google_auth_httplib2.AuthorizedHttp(
            creds, http=_http(300)
        )
        return build(api, version, http=http, cache_discovery=False)

    return svc("people", "v1"), svc("tasks", "v1")


def build_reports(settings: Settings, user: str):
    """A delegated Reports client, for reading licence seat usage.

    Built with REPORTS_SCOPE on top of the seed scopes, and only ever called
    by `--fit-to-licenses`; see the comment above REPORTS_SCOPE for why that
    scope is not just added to SEED_SCOPES.
    """
    import google_auth_httplib2
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    creds = service_account.Credentials.from_service_account_file(
        _resolve_key_path(settings), scopes=SEED_SCOPES + [REPORTS_SCOPE]
    ).with_subject(_subject(user))
    http = google_auth_httplib2.AuthorizedHttp(
        creds, http=_http(120)
    )
    return build("admin", "reports_v1", http=http, cache_discovery=False)


def build_directory_readonly(settings: Settings, user: str):
    """A delegated Directory client, read-only, for `--all-users`.

    Isolated to DIRECTORY_READONLY_SCOPE alone -- same pattern as
    build_reports() and build_people_tasks() -- so a tenant that has not
    granted directory read still lets every other seeding call succeed.
    """
    import google_auth_httplib2
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    creds = service_account.Credentials.from_service_account_file(
        _resolve_key_path(settings), scopes=[DIRECTORY_READONLY_SCOPE]
    ).with_subject(_subject(user))
    http = google_auth_httplib2.AuthorizedHttp(
        creds, http=_http(120)
    )
    return build("admin", "directory_v1", http=http, cache_discovery=False)


def build_directory_groups(settings: Settings, user: str):
    """A delegated Directory client that can create GROUPS.

    Isolated to GROUP_WRITE_SCOPE alone, like every other opt-in scope here:
    a tenant that has not authorised group creation still lets the rest of
    the seed succeed, instead of failing every delegated call with
    unauthorized_client.
    """
    import google_auth_httplib2
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    creds = service_account.Credentials.from_service_account_file(
        _resolve_key_path(settings), scopes=[GROUP_WRITE_SCOPE]
    ).with_subject(_subject(user))
    http = google_auth_httplib2.AuthorizedHttp(
        creds, http=_http(120)
    )
    return build("admin", "directory_v1", http=http, cache_discovery=False)


def build_gmail_purge(settings: Settings, user: str):
    """A delegated Gmail client that can PERMANENTLY delete.

    Isolated to GMAIL_PURGE_SCOPE alone, like every other opt-in scope here.
    Returns None when the grant is missing, so the caller falls back to
    trash() instead of failing the reset -- an ungranted scope costs the
    purge, not the run.
    """
    import google_auth_httplib2
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    try:
        creds = service_account.Credentials.from_service_account_file(
            _resolve_key_path(settings), scopes=[GMAIL_PURGE_SCOPE]
        ).with_subject(_subject(user))
        http = google_auth_httplib2.AuthorizedHttp(
            creds, http=_http(120))
        return build("gmail", "v1", http=http, cache_discovery=False)
    except Exception:      # noqa: BLE001 - absence is an answer, not an error
        return None


def build_gmail_settings(settings: Settings, user: str):
    """A delegated Gmail client that can read and write mailbox settings.

    Isolated to GMAIL_SETTINGS_SCOPE + GMAIL_SHARING_SCOPE alone, like every
    other opt-in scope here. Returns None when the grant is missing, so a
    tenant that has not authorised settings still gets the rest of the seed
    -- an ungranted scope costs --gmail-settings, not the run.
    """
    import google_auth_httplib2
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    try:
        creds = service_account.Credentials.from_service_account_file(
            _resolve_key_path(settings),
            scopes=[GMAIL_SETTINGS_SCOPE, GMAIL_SHARING_SCOPE]
        ).with_subject(_subject(user))
        http = google_auth_httplib2.AuthorizedHttp(
            creds, http=_http(120))
        return build("gmail", "v1", http=http, cache_discovery=False)
    except Exception:      # noqa: BLE001 - absence is an answer, not an error
        return None


def _build_directory_readwrite(settings: Settings, user: str):
    """A delegated Directory client that can create accounts -- for
    --create-users and --create-until-full. Needs
    provision.DIRECTORY_WRITE_SCOPE granted alongside the seeder's own
    scopes, not just the read-only one build_directory_readonly() uses.
    """
    import google_auth_httplib2
    import provision
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    creds = service_account.Credentials.from_service_account_file(
        _resolve_key_path(settings),
        scopes=SEED_SCOPES + [provision.DIRECTORY_WRITE_SCOPE],
    ).with_subject(_subject(user))
    http = google_auth_httplib2.AuthorizedHttp(
        creds, http=_http(120)
    )
    return build("admin", "directory_v1", http=http, cache_discovery=False)


# ======================================================================
# Licence capacity
# ======================================================================
def _parse_seats(parameters: list[dict]) -> dict:
    """Turn `usageReports[0].parameters` into total/used/available seats.

    `intValue` arrives as a string ("10" not 10), and any edition the tenant
    does not hold is simply absent from the report -- so both defaults are
    zero and the sums are over the edition the org actually has.
    """
    values = {}
    for p in parameters:
        name = p.get("name", "")
        raw = p.get("intValue")
        if raw is not None:
            values[name] = int(raw)
    total = sum(values.get(f"accounts:{t}", 0) for t, _ in SEAT_PARAMS)
    used = sum(values.get(f"accounts:{u}", 0) for _, u in SEAT_PARAMS)
    return {"total": total, "used": used, "available": total - used,
            "parameters": values}


def seat_report(settings: Settings, reports=None) -> dict:
    """Read Google Workspace seat usage from the Reports API.

    Runs as SOURCE_ADMIN because the Reports API only answers to an
    administrator. `reports` is injectable for tests; the default builds a
    delegated client. Reports lag up to a day, so the most recent non-empty
    report in the last week is used.
    """
    admin = os.getenv("SOURCE_ADMIN")
    if not admin:
        raise RuntimeError(
            "SOURCE_ADMIN must be set to a super admin of the source domain "
            "to read licence usage."
        )
    if reports is None:
        reports = build_reports(settings, admin)
    params = ",".join(f"accounts:{p}" for pair in SEAT_PARAMS for p in pair)
    for back in range(1, 8):
        d = (datetime.now(timezone.utc) - timedelta(days=back)).strftime("%Y-%m-%d")
        resp = reports.customerUsageReports().get(date=d, parameters=params).execute()
        rows = (resp.get("usageReports") or [{}])[0].get("parameters") or []
        if rows:
            return _parse_seats(rows)
    raise RuntimeError("no licence usage report was available in the last week")


def _list_users(directory) -> set[str]:
    """Every primary email in the source domain, paged."""
    emails = set()
    token = None
    while True:
        resp = directory.users().list(
            customer="my_customer", pageToken=token, maxResults=500,
            fields="users(primaryEmail),nextPageToken",
        ).execute()
        for u in resp.get("users", []):
            emails.add(u["primaryEmail"])
        token = resp.get("nextPageToken")
        if not token:
            break
    return _unprotected(emails)


def entries_from_existing_users(existing_emails: set[str], domain: str) -> list[dict]:
    """Build seeding entries from every real account already in `domain`.

    Backs `--all-users`: unlike fit_entries() (which pads out to unused
    licence capacity with generated accounts), this never invents a user --
    it is exactly the tenant's real, current headcount, sorted for a stable
    seeding order across re-runs.
    """
    emails = sorted(e for e in existing_emails if e.endswith("@" + domain))
    entries = []
    for i, email in enumerate(emails):
        template = ORG[i % len(ORG)]
        entries.append({
            "local": email.split("@")[0], "email": email,
            "dept": template["dept"], "project": template["project"],
        })
    return entries


def discover_tenant_entries(settings: Settings) -> tuple[list[dict], str]:
    """
    The seeder's default source of users: every real account already in the
    tenant, discovered live via the Directory API. Returns
    (entries, warning) -- `warning` is empty on success, and non-empty (with
    `entries` falling back to the fixed 5-name ORG default) when discovery
    could not run at all, so a sandbox without SOURCE_ADMIN set or without
    the Directory scope granted yet still seeds something instead of hard
    failing on every ordinary invocation.

    `--all-users` (below) calls entries_from_existing_users() directly
    instead, precisely because it wants the opposite: a hard failure with a
    clear scope-to-grant message, not a silent fallback, when someone has
    explicitly asked to seed the real headcount.
    """
    admin = os.getenv("SOURCE_ADMIN")
    if not admin:
        return ([e | {"email": f"{e['local']}@{settings.source_domain}"}
                for e in ORG],
               "SOURCE_ADMIN is not set, so the real tenant headcount could "
               "not be read; falling back to the fixed 5-user default. Set "
               "SOURCE_ADMIN to a super admin to seed every real account.")
    try:
        directory = build_directory_readonly(settings, admin)
        existing = _list_users(directory)
    except Exception as exc:  # noqa: BLE001
        return ([e | {"email": f"{e['local']}@{settings.source_domain}"}
                for e in ORG],
               f"could not read the tenant's user list ({exc}); falling "
               f"back to the fixed 5-user default. Grant "
               f"{DIRECTORY_READONLY_SCOPE} to SEED_SA_KEY's client ID in "
               f"{settings.source_domain} to seed every real account.")
    entries = entries_from_existing_users(existing, settings.source_domain)
    if not entries:
        return ([e | {"email": f"{e['local']}@{settings.source_domain}"}
                for e in ORG],
               f"the directory returned no users in {settings.source_domain}; "
               f"falling back to the fixed 5-user default.")
    return entries, ""


# Prefixed onto every generated localpart. Empty keeps the historical names.
#
# Needed because deleting a Workspace user does NOT free its address: Google
# holds the account restorable for 20 days and the email stays taken for that
# whole time. So a wipe-and-recreate cycle that reuses the same names fails
# with "Entity already exists" until the deletions age out -- and the fixed
# GENERATED_LOCALPARTS list means the seeder would otherwise ask for exactly
# the names it just deleted.
#
# A prefix also makes a run identifiable after the fact: r2-aiden.kumar28 came
# from the second reseed, which the ledger alone cannot tell you.
GENERATED_PREFIX = os.getenv("SEED_LOCALPART_PREFIX", "")

# How often a long fan-out says it is still alive. Module level so both
# heartbeats share it and a test can run one without waiting half a
# minute for a single line.
HEARTBEAT_EVERY_SEC = 30.0


def _generated_localpart(i: int, taken: set[str]) -> str:
    base = GENERATED_LOCALPARTS[i] if i < len(GENERATED_LOCALPARTS) \
        else f"seeduser{i + 1}"
    base = f"{GENERATED_PREFIX}{base}" if GENERATED_PREFIX else base
    candidate, n = base, 1
    while candidate in taken:
        n += 1
        candidate = f"{base}{n}"
    return candidate


def fit_entries(entries: list[dict], available: int,
                existing_emails: set[str], domain: str) -> list[dict]:
    """Fit the requested user list to the tenant's licence headroom.

    * Users that already exist are always kept: they occupy seats already
      counted in the `used` figure, so keeping them never over-subscribes.
    * New users are admitted up to `available`; the list is truncated if it
      asks for more than the tenant can seat.
    * Unused headroom is filled with generated localparts, so a trial's
      licences are actually exercised -- the point of seeding a sandbox up
      to capacity.
    """
    present = [e for e in entries if e["email"] in existing_emails]
    missing = [e for e in entries if e["email"] not in existing_emails]
    room = max(available, 0)
    kept = missing[:room]
    used_local = {e["local"] for e in present} | {e["local"] for e in kept}
    i = 0
    while len(kept) < room:
        lp = _generated_localpart(i, used_local)
        used_local.add(lp)
        template = ORG[(len(present) + len(kept)) % len(ORG)]
        kept.append({"local": lp, "email": f"{lp}@{domain}",
                     "dept": template["dept"], "project": template["project"]})
        i += 1
    return present + kept


# ======================================================================
# Per-user worker
# ======================================================================
# The per-user services this seeder writes, in the order it writes them.
# Named here so --only can be validated against the real list rather than a
# second copy of it that drifts.
# --fixtures-only: run each cohort user's named fixtures and nothing else, on users already seeded too
# (every fixture is idempotent). How a fixture added after the cohort's seed reaches it.
FIXTURES_ONLY = False

SEEDABLE = ("drive", "gmail", "calendar", "chat", "contacts", "tasks",
           "gmail_settings")

# Shared drives on by default.
#
# It was 0, so a seed launched without thinking about it produced none --
# and a corpus with no shared drive cannot exercise shared_drives.py at all.
# A 200-user, thirteen-hour run finished with zero of them for exactly that
# reason: the flag was simply not passed.
#
# Safe to default on only because seed_shared_drives.seed() is idempotent
# now. It used to create unconditionally, so every re-run added another
# SEEDED-SD-1 -- this tenant has two.
#
# Three, not more: they are tenant-wide objects, one per drive-level role is
# what the migration path needs to exercise, and they are not free.
DEFAULT_SHARED_DRIVES = 3


def _existing_drive_items(drive, settings: Settings, limit: int = 6) -> dict:
    """A few already-seeded file ids, for a run that is not seeding Drive.

    Mail, calendar and chat all embed Drive links -- that is the whole point
    of seeding them, since link rewriting is the thing a migration has to
    get right. A --only=chat pass has no fresh corpus to draw ids from, so
    it reads a handful out of the tree a previous run left behind.

    Best-effort: no MIGRATION-TEST tree yet just means no links, which is
    strictly better than refusing to seed chat at all.
    """
    retry = _retry_factory(settings)
    try:
        roots = retry(lambda: drive.files().list(
            q=("'root' in parents and 'me' in owners and trashed = false "
               "and name = 'MIGRATION-TEST'"),
            pageSize=1, fields="files(id)", spaces="drive").execute())()
        found = roots.get("files") or []
        if not found:
            return {}
        kids = retry(lambda: drive.files().list(
            q=(f"'{found[0]['id']}' in parents and trashed = false "
               "and mimeType != 'application/vnd.google-apps.folder'"),
            pageSize=limit, fields="files(id)", spaces="drive").execute())()
        return {f"existing-{i}": f["id"]
                for i, f in enumerate(kids.get("files") or [])}
    except Exception as exc:      # noqa: BLE001 - links are a nicety here
        print(f"  ! could not find existing drive files for links: {str(exc)[:120]}")
        return {}


def _already_seeded(drive, settings: Settings) -> bool:
    """Has this user already been through the corpus builder?

    One cheap Drive lookup, so a run whose --users list overlaps a PRIOR
    run's -- the ordinary case once a second machine's range catches up to
    the first, since nothing here coordinates between them -- adds a
    second full corpus on top of the first instead of skipping. Nothing in
    seed_gmail/seed_calendar/CorpusBuilder checks for existing content
    before creating more; this is the one check that stands in for all of
    them, since drive, gmail, calendar, contacts and tasks are always
    seeded together in the same pass.

    Best-effort: a lookup that fails (network blip, scope not yet
    propagated) reads as "not seeded" rather than aborting the user --
    the cost of a false negative is a duplicate corpus, which is what
    happens today anyway; the cost of a false positive would be silently
    seeding nothing at all.
    """
    retry = _retry_factory(settings)
    try:
        found = retry(lambda: drive.files().list(
            q=("'root' in parents and 'me' in owners and trashed = false "
               "and name = 'MIGRATION-TEST'"),
            pageSize=1, fields="files(id)", spaces="drive").execute())()
        return bool(found.get("files"))
    except Exception:      # noqa: BLE001 - see docstring
        return False


def seed_one_user(settings: Settings, entry: dict, all_users: list[str],
                  external: str, scale: str, mail_count: int,
                  event_count: int, edge_cases: bool,
                  target_gb_per_user: float | None = None,
                  groups: list[str] | None = None,
                  only: frozenset | None = None,
                  force_reseed: bool = False,
                  fill_until_full: bool = False,
                  fill_percent: float = 100.0,
                  account_limit_bytes: int | None = None) -> dict:
    user = entry["email"]
    # A cohort entry (fableplan2 P2.4) carries its own size, edge cases and fixtures; every key is optional.
    scale = entry.get("scale", scale)
    mail_count = entry.get("mail", mail_count)
    event_count = entry.get("events", event_count)
    edge_cases = entry.get("edge_cases", edge_cases)
    peers = [] if getattr(settings, "seed_solo", False) else [u for u in all_users if u != user]
    t0 = time.time()
    print(f"  [{user}] starting ({entry['dept']}, {entry['project']})")

    drive, gmail, cal = build_services(settings, user)
    chat = build_chat(settings, user)
    retry = _retry_factory(settings, limiter=_seed_drive_limiter(settings))

    # `only` narrows the run to one or more services -- everything not named
    # is skipped and reports zeroes, so a partial pass is visibly partial
    # rather than looking like a service that produced nothing.
    base_want = (lambda svc: not FIXTURES_ONLY and (only is None or svc in only))
    empty = {"note": "not requested"}

    # Corpus-building services duplicate on a second pass (see
    # _already_seeded's docstring); gmail_settings and the tenant-level
    # groups pass do not -- updateVacation/updatePop/etc. are idempotent
    # sets, not inserts, so a second pass there is a no-op, not a mess.
    # Only these six are worth the one extra Drive lookup to guard.
    corpus_services = frozenset({"drive", "gmail", "calendar", "chat",
                                "contacts", "tasks"})
    # A planned (--profile) user is made of marked items, so it resumes by itself; its finished services are
    # recorded on its root folder (profile_seed.done_services), which is what a rerun skips.
    plan = entry.get("plan")
    S = sys.modules[__name__]
    if plan:
        import profile_seed
    done = profile_seed.done_services(drive, retry) if plan and not force_reseed else set()
    already = (base_want("drive") and not force_reseed and not plan
              and _already_seeded(drive, settings))
    if already:
        print(f"  [{user}] already seeded (MIGRATION-TEST exists) -- "
              f"skipping corpus, re-run with --reseed to force a second one")
    want = (lambda svc: base_want(svc)
           and not (already and svc in corpus_services) and svc not in done)

    litems = {}
    if plan:
        drive_m, owed = (_drive_or_owed(lambda: profile_seed.build_drive(S, drive, user, plan, entry["pool"], retry), user)
                         if want("drive") else (dict(empty), False))
        if want("drive") and not owed:
            profile_seed.mark_done(drive, retry, "drive")
        if want("gmail") or want("calendar") or want("chat"):
            litems = profile_seed.link_items(S, drive, plan, entry["pool"], retry,
                                             entry.get("share"), user=user)
        if base_want("drive") and "sharing" not in done and (entry.get("share") or {}).get("outside"):
            profile_seed.share_outside(S, settings, drive, user, plan, entry["share"]["outside"], external, retry)
            profile_seed.mark_done(drive, retry, "sharing")
        items = {f"own-{i}": f for i, f in enumerate(litems.get("own", [])[:6])} or None
    elif want("drive"):
        builder = CorpusBuilder(drive, settings, user, peers, external, scale,
                                _media, retry, groups=groups)
        drive_m = builder.build(entry["dept"], entry["project"], edge_cases)
        items = drive_m.get("items")
    else:
        drive_m = dict(empty)
        # The link targets the other services embed. See _existing_drive_items.
        items = _existing_drive_items(drive, settings) \
            if (want("gmail") or want("calendar") or want("chat")) else None
    _content_step(user, base_want("drive"))

    if want("gmail") and plan:
        gmail_m = profile_seed.seed_mail(S, gmail, drive, user, peers, external, plan, litems, entry["msg_bytes"],
                                         _retry_factory(settings))
        if not gmail_m["failed"]:        # a message that failed is sent on the rerun (the chunk was not recorded)
            profile_seed.mark_done(drive, retry, "gmail")
    elif want("gmail"):
        gmail_m = seed_gmail(gmail, settings, user, peers, external, mail_count,
                             drive_items=items)
        gmail_m.update(seed_drafts(gmail, settings, user, peers))
    else:
        gmail_m = dict(empty)
    _content_step(user, base_want("gmail"))

    if want("gmail_settings"):
        gmail_settings = build_gmail_settings(settings, user)
        gmail_m.update(seed_gmail_settings(gmail_settings, settings, user, peers))
    _content_step(user, base_want("gmail_settings"))

    if want("calendar"):
        cal_m = seed_calendar(cal, settings, user, peers, external,
                              plan["calendar_base_events"] if plan else event_count,
                              drive_items=items, idempotent=bool(plan))
        secondary_m = seed_secondary_calendars(
            cal, settings, user, peers,
            count=plan["secondary_calendars"] if plan else 2)
        cal_m.update({"calendars": secondary_m.get("calendars", 0),
                      "calendar_events": secondary_m.get("calendar_events", 0),
                      "secondary_failed": secondary_m.get("failed", 0),
                      "secondary_skipped": secondary_m.get("skipped", 0)})
        cal_m["failed"] = cal_m.get("failed", 0) + secondary_m.get("failed", 0)
        if plan and not cal_m["failed"]:
            profile_seed.mark_done(drive, retry, "calendar")
    else:
        cal_m = dict(empty)
    _content_step(user, base_want("calendar"))

    chat_m = seed_chat(chat, settings, user, peers, external,
                       user.split("@")[0], drive_items=items) \
        if want("chat") else dict(empty)
    if plan and want("chat"):
        profile_seed.mark_done(drive, retry, "chat")
    _content_step(user, base_want("chat"))

    # Separate credential (build_people_tasks, not build_services): contacts
    # and tasks write scopes are commonly granted on a different schedule
    # than drive/gmail/calendar/chat, and a missing grant here must not touch
    # anything already seeded successfully above.
    if want("contacts") or want("tasks"):
        people, tasks = build_people_tasks(settings, user)
        contacts_m = seed_contacts(people, settings, user, peers, external,
                                   count=plan["contacts"] if plan else 25,
                                   idempotent=bool(plan)) \
            if want("contacts") else dict(empty)
        tasks_m = seed_tasks(tasks, settings, count=plan["tasks"] if plan else 20,
                             idempotent=bool(plan)) if want("tasks") else dict(empty)
    else:
        contacts_m = tasks_m = dict(empty)
    for svc in ("contacts", "tasks"):
        result = contacts_m if svc == "contacts" else tasks_m
        if plan and want(svc) and not result.get("failed") and not result.get("note"):
            profile_seed.mark_done(drive, retry, svc)
    _content_step(user, base_want("contacts"))
    _content_step(user, base_want("tasks"))

    # The cohort's named fixtures (data-generator/fixtures.py), after the standard content so they can link to it.
    fixture_m = {}
    if entry.get("fixtures") and (FIXTURES_ONLY or not already):
        import fixtures
        fixture_m = fixtures.run_all(entry["fixtures"], fixtures.Ctx(
            seed=sys.modules[__name__], settings=settings, user=user, peers=peers, external=external,
            drive=drive, gmail=gmail, cal=cal, retry=retry, items=items, params=entry.get("params") or {},
            build_people_tasks=lambda: build_people_tasks(settings, user)))
        print(f"  [{user}] fixtures: " + ", ".join(f"{k}={v.get('made', 0)}" + (f" ({len(v['notes'])} note(s))" if v.get("notes") else "")
                                                   for k, v in fixture_m.items()))

    # Last: every other pass has to finish first so storageQuota.usage
    # reflects everything they wrote, not just some of it.
    fill_m = {"filler_files": 0, "filler_bytes": 0, "note": ""}
    if target_gb_per_user or fill_until_full:
        # A fresh client, not the `drive` object above: that one has by now
        # handled hundreds of small requests over several minutes on the
        # same httplib2 connection, and a large (100MB+) resumable upload
        # on a connection in that state is exactly the shape of request
        # that surfaced "Redirected but the response is missing a
        # Location: header" in production -- confirmed reproducible on
        # every single user in a real run, always at this step, never
        # during the small-file corpus pass on the same connection.
        # httplib2's connection reuse is the documented culprit for this
        # class of failure; a new connection sidesteps it entirely.
        fresh_drive, _, _ = build_services(settings, user)
        fill_m = top_up_storage(fresh_drive, settings, user,
                                None if fill_until_full else target_gb_per_user,
                                fill_percent=fill_percent,
                                account_limit_bytes=account_limit_bytes)

    elapsed = round(time.time() - t0, 1)
    # .get() throughout, not [] -- a service that was skipped (--only) or
    # that failed before it could fill in its counters has no key here, and
    # a KeyError while PRINTING the summary loses the whole user's result
    # after the work is already done and committed.
    print(f"  [{user}] done in {elapsed}s: {drive_m.get('total_files', 0)} files, "
          f"{drive_m.get('folders', 0)} folders, {drive_m.get('comments', 0)} comments, "
          f"{gmail_m.get('messages', 0)} messages, {gmail_m.get('drafts', 0)} drafts, "
          f"{cal_m.get('events', 0)} events, "
          f"{cal_m.get('calendars', 0)} secondary calendars, "
          f"{chat_m.get('messages', 0)} chat messages in {chat_m.get('spaces', 0)} spaces"
          + (f" ({chat_m['note']})" if chat_m.get("note") else "")
          + f", {contacts_m.get('contacts', 0)} contacts"
          + (f" ({contacts_m['note']})" if contacts_m.get("note") else "")
          + f", {tasks_m.get('tasks', 0)} tasks"
          + (f" ({tasks_m['note']})" if tasks_m.get("note") else "")
          + (f", vacation/pop/imap/fwd/delegate: "
             f"{gmail_m.get('vacation', 0)}/{gmail_m.get('pop', 0)}/"
             f"{gmail_m.get('imap', 0)}/{gmail_m.get('forwarding_addresses', 0)}/"
             f"{gmail_m.get('delegates', 0)}"
             if want("gmail_settings") else "")
          + (f" ({gmail_m['note']})"
             if want("gmail_settings") and gmail_m.get("note") else "")
          + (f", {fill_m['filler_files']} filler file(s) "
             f"({fill_m.get('usage_before_gb', 0):.1f}GB -> "
             f"{fill_m.get('usage_after_gb', 0):.1f}GB)"
             if target_gb_per_user else "")
          + (f" ({fill_m['note']})" if fill_m.get("note") else "")
          # Say what was deliberately not attempted. Without this a --only
          # run prints "0 files, 0 messages, 0 events" for every user, which
          # is indistinguishable in the transcript from a seed whose
          # credentials were wrong -- and that transcript is what anyone
          # judges the run by afterwards.
          + (f"  [only: {','.join(sorted(only))}]" if only else ""))
    return {"user": user, "dept": entry["dept"], "project": entry["project"],
            "drive": drive_m, "gmail": gmail_m, "calendar": cal_m,
            "chat": chat_m, "contacts": contacts_m, "tasks": tasks_m,
            "storage": fill_m, "fixtures": fixture_m, "elapsed_sec": elapsed}


def account_shares(settings: Settings, users: list[str]) -> dict[str, int]:
    """email -> that account's own storage share in bytes, from its licence.

    Empty when the licences cannot be read, and an account whose licence is
    not in the table is simply absent -- top_up_storage() skips those and says
    so, rather than filling toward a number nobody knows.
    """
    import tenant_inventory
    by_email, err = tenant_inventory.licenses(settings, "source")
    if err:
        print(f"  ! could not read licences ({err}) -- accounts whose storage "
              "share is unknown will be skipped", flush=True)
        return {}
    shares = {u: tenant_inventory.SKU_STORAGE_BYTES[by_email[u.lower()]]
              for u in users
              if by_email.get(u.lower()) in tenant_inventory.SKU_STORAGE_BYTES}
    known = sorted({v for v in shares.values()})
    print(f"  Storage share per account (from its licence): "
          f"{len(shares)} of {len(users)} known"
          + (f", {', '.join(f'{v / 2**30:,.0f} GB' for v in known)}" if known else ""),
          flush=True)
    return shares


def top_up_one_user(settings: Settings, user: str,
                    target_gb_per_user: float | None,
                    fill_percent: float = 100.0,
                    account_limit_bytes: int | None = None) -> dict:
    """The --top-up-only path: check and fill storage only, safe to re-run
    any number of times without duplicating mail, drive content, contacts or
    tasks -- see top_up_storage()'s docstring for why a second pass is
    sometimes needed (Gmail's usage accounting lags real time)."""
    drive, _gmail, _cal = build_services(settings, user)
    t0 = time.time()
    m = top_up_storage(drive, settings, user, target_gb_per_user,
                       fill_percent=fill_percent,
                       account_limit_bytes=account_limit_bytes)
    elapsed = round(time.time() - t0, 1)
    print(f"  [{user}] top-up in {elapsed}s: {m['usage_before_gb']:.1f}GB -> "
         f"{m['usage_after_gb']:.1f}GB ({m['filler_files']} filler file(s))"
         + (f" -- {m['note']}" if m.get("note") else ""), flush=True)
    return {"user": user, "storage": m, "elapsed_sec": elapsed}


def trim_one_user(settings: Settings, user: str, share_bytes: int | None,
                  apply: bool = False) -> dict:
    """The --trim-filler path: one account back down to its own share."""
    drive, _gmail, _cal = build_services(settings, user)
    t0 = time.time()
    m = trim_filler(drive, settings, user, share_bytes, apply=apply)
    gb = lambda b: f"{b / 2**30:,.1f}GB"      # noqa: E731
    what = "deleted" if apply else "would delete"
    n, b = (m["files"], m["bytes"]) if apply else (m["planned_files"], m["planned_bytes"])
    print(f"  [{user}] {gb(m['usage_bytes'])} vs share "
          f"{gb(share_bytes or 0)}: {what} {n:,} filler file(s) ({gb(b)})"
          + (f" -- {m['note']}" if m["note"] else ""), flush=True)
    return {"user": user, "trim": m, "elapsed_sec": round(time.time() - t0, 1)}


def reset_one_user(settings: Settings, user: str) -> dict:
    drive, gmail, cal = build_services(settings, user)
    chat = build_chat(settings, user)
    people, tasks = build_people_tasks(settings, user)
    return {
        "user": user,
        "drive": reset_drive(drive, settings),
        "gmail": reset_gmail(gmail, settings,
                             build_gmail_purge(settings, user)),
        "calendar": reset_calendar(cal, settings),
        "chat": reset_chat(chat, settings, user.split("@")[0]),
        "contacts": reset_contacts(people, settings),
        "tasks": reset_tasks(tasks, settings),
    }


# ======================================================================
# --profile: a synthetic organisation drawn from a real one's shape (profile_plan.py, profile_seed.py)
# ======================================================================
def _profile_step(args, settings, total_users: int):
    """Plan, price and (live) probe, before anything is written. Returns (exit code or None, plans, context)."""
    import profile_plan as pp
    import profile_seed
    import resources
    profile = pp.load(args.profile)
    n_cohort = 0
    if args.cohort:
        import fixtures
        n_cohort = len(fixtures.load_cohort(args.cohort)["users"])
    # Reserve the administrator's seat as well as every existing cohort
    # account. The campaign cohort does not contain the source admin, so this
    # remains conservative if SOURCE_ADMIN is unavailable to an offline plan.
    fixed_users = n_cohort + 1
    if total_users > args.seat_limit:
        sys.exit(f"--users {total_users} exceeds --seat-limit {args.seat_limit} (Business Starter ceiling includes the admin)")
    n = total_users - fixed_users
    if n < 1:
        sys.exit(f"--users {total_users} leaves no room for profile users beside admin 1 + cohort {n_cohort}")
    try:
        link_split = pp.validate_link_kind_split(args.link_kind_split)
    except (TypeError, ValueError) as exc:
        sys.exit(f"--link-kind-split: {exc}")
    plans = pp.plan(profile, n, args.seed, link_kind_split=link_split)
    if args.mail_share < 1:
        # The profile's mail is ~1 MB a message through the box's upload: 648 GB, 200 h for 214 users (23 Nov 2026).
        plans = pp.scale_messages(plans, args.mail_share)
    mix = pp.file_mix(profile)
    largest = profile["summary"]["largest_bytes"]["max"]
    if args.pool_gb <= 0 or args.pool_max_file_mb <= 0:
        sys.exit("--pool-gb and --pool-max-file-mb must be positive")
    cap = min(largest, int(args.pool_max_file_mb * 2**20))
    sizes = pp.pool_sizes(mix, int(args.pool_gb * 1e9), cap)
    pool_bytes = sum(sum(v) for v in sizes.values())
    rate = args.upload_mb_per_sec
    rate_source = "explicit --upload-mb-per-sec"
    if rate is None:
        if args.plan_only:
            rate = pp.RECORDED_PLAN_UPLOAD_MB_PER_SEC
            rate_source = "offline assumption: 23 Nov 2026 5-user profile-seed upload probe"
        else:
            who = args.pool_user or os.getenv("SOURCE_ADMIN") or settings.source_admin
            print(f"\nProbing the upload rate for {args.probe_seconds:g}s as {who} ...", flush=True)
            try:
                rate = profile_seed.probe_upload(sys.modules[__name__], settings, who, args.probe_seconds) / 1e6
                rate_source = f"live {args.probe_seconds:g}s upload probe"
            except Exception as exc:      # noqa: BLE001 - only the daily cap is carried past
                if not _is_daily_cap(exc):
                    raise
                # The probe uploads, and uploads count against the tenant's daily byte cap: refused, it killed the
                # whole seed before any mail could go up (VM, 29 Nov 2026). The recorded rate prices the plan instead.
                rate = pp.RECORDED_PLAN_UPLOAD_MB_PER_SEC
                rate_source = "recorded rate: the live probe was refused by Google's daily byte cap"
    workers = args.workers
    if not workers:
        try:
            workers = resources.recommend()["seed_workers"]
        except Exception:      # noqa: BLE001
            workers = 3
    drive_rate = args.drive_per_sec or resources.DRIVE_WRITES_PER_SEC
    mail_rate = args.mail_per_sec or float(os.getenv("SEED_WRITES_PER_SEC_PER_USER", "2.0"))
    per_user_rate = float(os.getenv("SEED_WRITES_PER_SEC_PER_USER", "2.0"))
    sharing = pp.sharing(plans, args.seed)
    pool_files = profile_seed.pool_file_count(mix, int(args.pool_gb * 1e9), cap)
    directory_rate = (args.directory_per_sec if args.directory_per_sec is not None
                      else pp.DEFAULT_DIRECTORY_REQUESTS_PER_SEC)
    b = pp.budget(plans, upload_bps=rate * 1e6, drive_per_sec=drive_rate, mail_per_sec=mail_rate,
                  directory_per_sec=directory_rate, workers=workers,
                  pool_bytes=pool_bytes, pool_files=pool_files, max_hours=args.max_hours,
                  seed=args.seed, per_user_per_sec=per_user_rate, new_accounts=n,
                  fixed_users=fixed_users)
    planned_seats = b["users"] + n_cohort + 1
    print(f"\nProfile plan: {planned_seats} of {args.seat_limit} tenant seats = admin 1 + existing cohort {n_cohort} "
          f"(including twins) + {b['users']} new profile users; seed {args.seed}")
    print(f"  new accounts to create: {b['new_accounts']:,} (assuming generated pNNN addresses are unused)")
    print(f"  total planned service items: {b['items']:,}; cohort fixture content is already present and excluded from work totals")
    c = b["items_by_service"]
    print(f"  Drive     : {c['drive_files']:,} files ({b['files']:,} user files + {c['department_files']:,} department + "
          f"{c['drive_files'] - b['files'] - c['department_files']:,} pool/shared-drive), "
          f"{c['drive_folders']:,} folders, {c['shared_drives']:,} shared drives, {c['drive_permissions']:,} ACL writes")
    print(f"  Gmail     : {c['gmail_messages']:,} messages, {c['gmail_labels']:,} labels, {c['gmail_delegates']:,} mailbox delegates")
    print(f"  Gmail settings: {c['gmail_settings_writes']:,} writes + {c['gmail_settings_reads']:,} existence reads "
          f"({c['gmail_settings_requests']:,} API calls) across {c['gmail_settings_users']:,} mailboxes "
          f"(vacation {c['gmail_vacation_settings']:,}, POP {c['gmail_pop_settings']:,}, "
          f"IMAP {c['gmail_imap_settings']:,}, forwarding {c['gmail_forwarding_addresses']:,}, "
          f"personal delegates {c['gmail_user_delegates']:,})")
    print(f"  Calendar  : {c['calendar_events']:,} events, {c['secondary_calendars']:,} secondary calendars")
    print(f"  Contacts  : {c['contacts']:,} contacts, {c['contact_groups']:,} contact groups")
    print(f"  Tasks     : {c['tasks']:,} tasks, {c['task_lists']:,} lists")
    print(f"  Directory : {c['directory_users_created']:,} new accounts, {c['directory_user_lookups']:,} account lookups, "
          f"{c['directory_groups']:,} department groups, {c['directory_members']:,} group memberships")
    print(f"  Upload payloads across this box: {b['bytes_crossing_box'] / 1e9:,.1f} GB = pool "
          f"{b['pool_bytes'] / 1e9:,.2f} GB + mail {b['mail_bytes'] / 1e9:,.1f} GB "
          f"({b['msg_bytes'] / 1e3:,.1f} KB/message; API metadata excluded)")
    print(f"  Drive content copied inside the tenant: {b['drive_bytes_planned'] / 1e9:,.0f} GB planned; "
          f"largest pool file {max(max(v) for v in sizes.values()) / 2**20:,.0f} MiB "
          f"(cap {args.pool_max_file_mb:g} MiB; profile maximum {largest / 2**30:,.2f} GiB)")
    if args.pool_max_file_mb > 128:
        print(f"  large pool uploads are resumable and streamed from scratch storage; peak temporary disk is one pool file, "
              f"up to {max(max(v) for v in sizes.values()) / 2**30:,.2f} GiB")
    if b["count_factor"] < 1:
        print(f"  MAIL COUNT FACTOR {b['count_factor']:.3f}: {b['messages_planned']:,} planned messages cut to {b['messages']:,}")
    phases = b["phase_hours"]
    print(f"  phase hours : account creation {phases['account_creation']:.2f}, pool upload {phases['pool_upload']:.2f}, "
          f"directory sharing {phases['directory_sharing']:.2f}, Drive {phases['drive']:.2f}, Gmail {phases['gmail']:.2f}, "
          f"Gmail settings {phases['gmail_settings']:.2f}, Calendar {phases['calendar']:.2f}, "
          f"Contacts {phases['contacts']:.2f}, Tasks {phases['tasks']:.2f}, "
          f"mail upload {b['upload_hours'] - phases['pool_upload']:.2f}; total sequential estimate {b['hours']:.1f} h")
    print(f"  rates       : upload {rate:.2f} MB/s ({rate_source}); {drive_rate:g} Drive writes/s tenant-wide "
          f"(resources.DRIVE_WRITES_PER_SEC); Gmail {mail_rate:g} messages/s per active user; "
          f"Calendar/People/Tasks and Gmail settings/Directory sharing {per_user_rate:g} API calls/s per active user "
          f"(SEED_WRITES_PER_SEC_PER_USER historical assumption); "
          f"Directory {directory_rate:g} sequential requests/s; workers {min(workers, max(1, b['users']))}; "
          f"limit --max-hours {args.max_hours:g}")
    split_text = ", ".join(f"{k}={v:.0%}" for k, v in link_split.items())
    print(f"  link mail   : {split_text} (" + ("DEFAULT_LINK_KIND_SPLIT assumption" if args.link_kind_split is None else "--link-kind-split") + ")")
    if b["refuse"]:
        print(f"REFUSED: {b['refuse']}. Nothing was written. Raise --max-hours, measure a faster rate, or seed fewer users.")
        return 1, plans, {}
    if b["count_factor"] < 1:
        plans = pp.scale_messages(plans, b["count_factor"])
    return (0 if args.plan_only else None), plans, {"mix": mix, "pool_bytes": pool_bytes, "cap": cap,
                                                       "msg_bytes": b["msg_bytes"], "sharing": sharing}


def _profile_entries(plans: list, domain: str, sharing: dict | None = None) -> list[dict]:
    width = max(3, len(str(len(plans))))
    out = []
    for i, p in enumerate(plans):
        local = f"{GENERATED_PREFIX}p{i + 1:0{width}d}"
        template = ORG[i % len(ORG)]
        out.append({"local": local, "email": f"{local}@{domain}", "dept": sharing["dept"][i] if sharing else template["dept"],
                    "project": template["project"], "plan": p})
    return out


def _narrow_cohort_entries(entries: list[dict], cohort: str | None,
                           users: str | None, profile_mode: bool = False) -> list[dict]:
    """--users names cohort localparts only; profile mode uses it as a seat count."""
    if not cohort or not users or profile_mode:
        return entries
    keep = {u.strip().lower() for u in users.split(",") if u.strip()}
    return [entry for entry in entries if entry["local"] in keep]


# ======================================================================
# CLI
# ======================================================================
def main(argv: list[str] | None = None) -> int:
    global _SEED_RUN
    ap = argparse.ArgumentParser(
        description="Seed or reset a sandbox organisation."
    )
    ap.add_argument("--confirm-domain", help="must match SOURCE_DOMAIN for any tenant write; not needed for --plan-only")
    ap.add_argument("--users", help="comma-separated localparts. Default: "
                                    "every user the tenant already has (live "
                                    "Directory lookup), falling back to "
                                    "alice,bob,carol,dave,erin if that "
                                    "lookup cannot run.")
    ap.add_argument("--scale", default="medium", choices=list(SCALES))
    ap.add_argument("--seed", type=int, default=0,
                    help="the campaign seed: the same seed makes the same content in every process "
                         "(default 0)")
    ap.add_argument("--cohort", metavar="FILE",
                    help="a cohort file (data-generator/cohorts/*.json): each user's name, size, content key and "
                         "named fixtures; replaces --users")
    ap.add_argument("--content-key", default="",
                    help="users seeded with the same key get the same content (twins). Default: each "
                         "user's own address, so every user differs but a re-run repeats")
    ap.add_argument("--external-email", default="external.tester@example.com")
    ap.add_argument("--mail", type=int, help="messages per user "
                                             "(default scales with --scale)")
    ap.add_argument("--events", type=int, help="events per user")
    ap.add_argument("--workers", type=int, default=0,
                    help="0 (default) sizes the pool to this machine; "
                         "see resources.py")
    ap.add_argument("--localpart-prefix", default="",
                    help="prefix every generated username. A deleted "
                         "Workspace address stays taken for 20 days, so a "
                         "wipe-and-recreate that reuses names fails with "
                         "'Entity already exists' until they age out.")
    ap.add_argument("--manifest", default="sandbox_manifest.json")
    ap.add_argument("--identities-out", default="identities.csv")
    ap.add_argument("--edge-cases", default="first",
                    choices=["first", "all", "none"],
                    help="full edge-case set on user 1, on everyone, or nobody")
    ap.add_argument("--yes", action="store_true",
                    help="skip the interactive 'long run?' confirmation. Meant "
                         "for callers that already enforce their own safety "
                         "gates (the web UI requires the source domain typed "
                         "back) -- without it, a non-interactive stdin makes "
                         "input() hang or EOF, and nothing gets seeded.")
    ap.add_argument("--create-users", action="store_true",
                    help="create the test accounts first if they do not exist "
                         "(needs admin.directory.user granted to SEED_SA_KEY)")
    ap.add_argument("--fit-to-licenses", action="store_true",
                    help="query the tenant's Google Workspace licence usage "
                         "and seed up to the available seats: the requested "
                         "list is truncated if it exceeds capacity, users "
                         "that already exist are always kept, and unused "
                         "seats are filled with generated users. Requires "
                         "--create-users and admin.reports.usage.readonly "
                         "granted to SEED_SA_KEY")
    ap.add_argument("--all-users", action="store_true",
                    help="same live discovery the default already does, but "
                         "fails loudly (with the scope to grant) instead of "
                         "silently falling back to the 5-user default if "
                         "SOURCE_ADMIN or the Directory scope is missing -- "
                         "for when you need to be sure it actually read the "
                         "tenant. Not a licence-capacity guess like "
                         "--fit-to-licenses (which creates new accounts up "
                         "to unused seats; this only ever seeds accounts "
                         "that already exist). Requires "
                         "admin.directory.user.readonly granted to "
                         "SEED_SA_KEY, and SOURCE_ADMIN set.")
    ap.add_argument("--create-until-full", action="store_true",
                    help="ignore --users/--all-users/--fit-to-licenses; "
                         "generate and create accounts one at a time until "
                         "the Directory API itself refuses one (out of "
                         "licences, typically), then seed data for exactly "
                         "the ones that succeeded. The empirical answer to "
                         "'how many licences are actually free' when "
                         "--fit-to-licenses's Reports API is lagging. "
                         "Requires --create-users.")
    ap.add_argument("--groups", action="store_true",
                    help="also create Google Groups, their members, one "
                         "nested group, and group-typed Drive ACLs. Needs "
                         "admin.directory.group granted. Off by default "
                         "because it is a tenant-level write that the other "
                         "seeding scopes do not cover.")
    ap.add_argument("--reseed", action="store_true",
                    help="seed a user's corpus again even if MIGRATION-TEST "
                         "already exists. Off by default: a --users range "
                         "that overlaps a prior run adds a second full "
                         "corpus on top of the first rather than skipping, "
                         "which is what this flag is for when that is "
                         "actually wanted.")
    ap.add_argument("--big-file-mb", type=int, default=0, metavar="MB",
                    help="seed one file of MB megabytes per user and a mail "
                         "linking to it the way Gmail links an attachment it "
                         "was too large to send (>25 MB). Off by default: it "
                         "is tens of MB of upload per user, and the case is "
                         "one a rehearsal opts into. 30 covers the ceiling.")
    ap.add_argument("--shared-drives", type=int, default=DEFAULT_SHARED_DRIVES,
                    metavar="N",
                    help=f"also create N Shared Drives (SEEDED-SD-*) once the "
                         f"per-user seed finishes (default {DEFAULT_SHARED_DRIVES}; "
                         f"0 disables). Shared drives belong to no user, so "
                         f"nothing else here creates them and shared_drives.py "
                         f"has nothing to migrate without this. Members are "
                         f"taken from the seeded users, one per drive-level "
                         f"role. Idempotent: re-running reuses a drive of the "
                         f"same name rather than making a second.")
    ap.add_argument("--reset", action="store_true", help="DELETE everything")
    ap.add_argument("--solo", action="store_true",
                    help="seed each listed user as if alone in a tenant of its "
                         "own -- the shape of one client user moved in from "
                         "elsewhere: no colleague in any share, invite, mail or "
                         "chat, no company-wide (domain) share, no groups, no "
                         "shared drives. Outside sharing (--external-email) stays.")
    ap.add_argument("--target-gb-per-user", type=float, default=None,
                    help="after normal seeding, add large filler files until "
                         "each user's total Workspace storage (Gmail+Drive+"
                         "Photos, pooled) reaches this many GB. Filler lives "
                         "under the same MIGRATION-TEST root --reset already "
                         "cleans up. Gmail's own usage accounting lags real "
                         "time, so a run right after heavy mail seeding can "
                         "undershoot; re-run with --top-up-only afterwards.")
    ap.add_argument("--only", default="", metavar="SERVICES",
                    help="seed only these services (comma-separated: "
                         + ",".join(SEEDABLE) + "). Everything else is "
                         "skipped and reports zero. For topping up one "
                         "service on an existing corpus -- e.g. chat, once "
                         "the Chat app is configured and the 404s stop.")
    ap.add_argument("--profile", metavar="FILE",
                    help="a profile (data-generator/profiles/*.json: numbers only): seed users whose files, folders, "
                         "file types, mail, threads and labels follow its shape. With it --users is the total tenant seat "
                         "count (admin and cohort included) and --seed makes the same plan. Prints items, bytes across this box and "
                         "hours first, and refuses past --max-hours")
    ap.add_argument("--plan-only", action="store_true", help="with --profile: print the plan and its cost, write nothing; "
                                                              "uses the recorded upload rate unless overridden")
    ap.add_argument("--mail-share", type=float, default=1.0,
                    help="with --profile: seed this share of the profile's messages in every mailbox (0.15 = 15%%)")
    ap.add_argument("--link-kind-split", type=json.loads, default=None, metavar="JSON",
                    help="with --profile: JSON weights for own, colleague, shared_drive, folder, deleted and outside link mail; "
                         "default is profile_plan.DEFAULT_LINK_KIND_SPLIT (40/25/10/10/5/10 percent)")
    ap.add_argument("--max-hours", type=float, default=12.0, help="with --profile: refuse a plan that takes longer (default 12)")
    ap.add_argument("--upload-mb-per-sec", type=float, default=None,
                    help="with --profile: this box's upload rate in MB/s. Live default: a --probe-seconds upload; offline --plan-only default: the recorded 1.84 MB/s probe")
    ap.add_argument("--probe-seconds", type=float, default=60.0)
    ap.add_argument("--drive-per-sec", type=float, default=None,
                    help="with --profile: tenant-wide Drive writes a second (default resources.DRIVE_WRITES_PER_SEC)")
    ap.add_argument("--mail-per-sec", type=float, default=None,
                    help="with --profile: messages a second per mailbox (default env SEED_WRITES_PER_SEC_PER_USER, 2)")
    ap.add_argument("--directory-per-sec", type=float, default=None,
                    help="with --profile: sequential Directory API requests/s for account lookups and creates "
                         "(default profile_plan.DEFAULT_DIRECTORY_REQUESTS_PER_SEC)")
    ap.add_argument("--seat-limit", type=int, default=300,
                    help="with --profile: tenant account ceiling including administrator and existing cohort (default Business Starter 300)")
    ap.add_argument("--pool-gb", type=float, default=5.0,
                    help="with --profile: the unique files uploaded once, from which every file is a server-side copy")
    ap.add_argument("--pool-max-file-mb", type=float, default=_FILLER_CHUNK_BYTES / 2**20,
                    help="with --profile: the largest pool file (it sits in memory twice while it uploads)")
    ap.add_argument("--pool-user", default="", help="with --profile: whose Drive holds the pool (default SOURCE_ADMIN)")
    ap.add_argument("--fixtures-only", action="store_true",
                    help="with --cohort: run each user's named fixtures only (idempotent), nothing else")
    ap.add_argument("--top-up-only", action="store_true",
                    help="skip every seeding step and only check/top up "
                         "storage toward --target-gb-per-user or "
                         "--fill-until-full. Safe to run repeatedly -- it "
                         "never touches mail, Drive documents, contacts or "
                         "tasks.")
    ap.add_argument("--trim-filler", action="store_true",
                    help="bring every account that is over its own storage "
                         "share back down to it by deleting filler files "
                         "(only filler-NNNN.bin inside MIGRATION-TEST). "
                         "Reports what it would do unless --trim-apply.")
    ap.add_argument("--trim-apply", action="store_true",
                    help="with --trim-filler: actually delete. Without it "
                         "nothing is deleted.")
    ap.add_argument("--fill-until-full", action="store_true",
                    help="top up storage to --fill-percent of each account's "
                         "OWN storage share, taken from its licence "
                         "(Business Starter 30 GB, Standard 2 TB, Plus 5 "
                         "TB) instead of a fixed --target-gb-per-user you "
                         "have to guess. Not Drive's reported limit: "
                         "Workspace storage is pooled, so that is the whole "
                         "tenant's pool, the same for every user. An "
                         "account whose licence is not recognised is "
                         "skipped and says so. Requires --top-up-only; "
                         "conflicts with --target-gb-per-user.")
    ap.add_argument("--fill-percent", type=float, default=80.0,
                    help="with --fill-until-full: what percentage of each "
                         "account's own storage share to fill toward "
                         "(default 80). Only meaningful together with "
                         "--fill-until-full.")
    args = ap.parse_args(argv)

    if not args.plan_only and not args.confirm_domain:
        ap.error("--confirm-domain is required for any tenant write")

    profile_users = 0
    if args.plan_only and not args.profile:
        sys.exit("--plan-only needs --profile")
    if args.profile:
        if not args.cohort:
            # Profile content is added beside the existing fixture cohort.
            # All 30 cohort accounts, including the twins, occupy seats even
            # though their fixture content is already on the source.
            args.cohort = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                      "cohorts", "fableplan2.json")
        try:
            profile_users = int(args.users or "")
        except ValueError:
            sys.exit("--profile: --users is a number (how many users in all), not a list of names")
        if profile_users < 1:
            sys.exit("--profile: --users must be at least 1")
        if args.seat_limit < 1:
            sys.exit("--seat-limit must be at least 1")
        if (args.reset or args.top_up_only or args.trim_filler or args.fill_until_full or args.create_until_full
                or args.all_users or args.fit_to_licenses):
            sys.exit("--profile seeds new users; it cannot be combined with --reset, --top-up-only, --trim-filler, "
                     "--fill-until-full, --create-until-full, --all-users or --fit-to-licenses")
        args.users = None
        # P0.6: the one address outside the tenant that is ever shared with (files, groups, the guest of an event)
        import profile_plan
        if args.external_email not in (ap.get_default("external_email"), profile_plan.OUTSIDE_ADDRESS):
            sys.exit(f"--profile: --external-email may only be {profile_plan.OUTSIDE_ADDRESS} (the operator's P0.6 address)")
        args.external_email = profile_plan.OUTSIDE_ADDRESS
        args.shared_drives = 0      # the profile's own shared drives are made before the users (profile_seed.seed_sharing)

    only = None
    if args.only:
        only = frozenset(x.strip().lower() for x in args.only.split(",") if x.strip())
        unknown = sorted(only - set(SEEDABLE))
        if unknown:
            sys.exit(f"--only: unknown service(s) {', '.join(unknown)}. "
                     f"Choose from {', '.join(SEEDABLE)}.")
        if not only:
            sys.exit("--only was given with no services")

    if args.fill_until_full and args.target_gb_per_user:
        sys.exit("--fill-until-full and --target-gb-per-user are two "
                 "different targets -- pick one.")
    if args.top_up_only and not (args.target_gb_per_user or args.fill_until_full):
        sys.exit("--top-up-only needs --target-gb-per-user or --fill-until-full")
    if args.fill_until_full and not args.top_up_only:
        sys.exit("--fill-until-full needs --top-up-only")
    if args.fill_until_full and not (0 < args.fill_percent <= 100):
        sys.exit(f"--fill-percent must be between 0 and 100, got "
                 f"{args.fill_percent}")
    # None means "the account's own limit" from here on -- top_up_storage()
    # and top_up_one_user() both already treat that as the signal to read
    # storageQuota.limit fresh per user rather than a fixed number.
    fill_target: float | None = (None if args.fill_until_full
                                 else args.target_gb_per_user)
    # corpus.py reads this from the environment rather than taking it as a
    # parameter: CorpusBuilder is constructed per user inside a worker, and
    # threading one more argument through every call site to carry an
    # opt-in extra is more edit than the extra is worth.
    if args.big_file_mb:
        os.environ["SEED_BIG_FILE_MB"] = str(args.big_file_mb)
    # Same channel for the randomness (corpus.stable_seed reads both).
    os.environ["SEED_CAMPAIGN"] = str(args.seed)
    if args.content_key:
        os.environ["SEED_CONTENT_KEY"] = args.content_key
    else:
        os.environ.pop("SEED_CONTENT_KEY", None)
    # Same channel, for the same reason, read by resources.seed_payload_mb()
    # when it sizes the pool below: _media() copies its buffer into a
    # BytesIO, so a filler chunk is resident once per user in flight. Left
    # unset when there is no top-up, because then nothing pays for it.
    if args.target_gb_per_user or args.fill_until_full:
        os.environ["SEED_FILLER_MB"] = str(_FILLER_CHUNK_BYTES // (1024 * 1024))

    if args.top_up_only and args.reset:
        sys.exit("--top-up-only makes no sense with --reset")
    if args.trim_apply and not args.trim_filler:
        sys.exit("--trim-apply needs --trim-filler")
    if args.trim_filler and (args.reset or args.top_up_only or args.fill_until_full
                             or args.create_users or args.target_gb_per_user):
        sys.exit("--trim-filler only removes filler; it cannot be combined with "
                 "--reset, --top-up-only, --fill-until-full, --create-users or "
                 "--target-gb-per-user.")

    global FIXTURES_ONLY
    if args.fixtures_only:
        if not args.cohort:
            sys.exit("--fixtures-only needs --cohort")
        FIXTURES_ONLY = True
        args.groups, args.shared_drives = False, 0
    settings = Settings()
    if not args.plan_only:      # a dry plan touches no tenant
        assert_sandbox(settings, args.confirm_domain)
        _use_own_key(settings)
        _mark_writer(settings.source_domain)
    settings.seed_solo = args.solo
    if args.solo:
        args.groups, args.shared_drives = False, 0
    profile_plans, profile_ctx = None, {}
    if args.profile:
        rc, profile_plans, profile_ctx = _profile_step(args, settings, profile_users)
        if rc is not None:
            return rc

    if args.fit_to_licenses and not args.create_users:
        sys.exit("--fit-to-licenses requires --create-users: it decides how "
                 "many accounts to create, so it only acts on that path.")
    if args.fit_to_licenses and args.reset:
        sys.exit("--fit-to-licenses makes no sense with --reset.")
    # Before ANY username is generated. --create-until-full builds its
    # candidate list far earlier than the seeding path does, so a later
    # assignment silently produced unprefixed accounts: a run asked for
    # "r2-" and created fiona@, george@, hannah@ -- exactly the names it
    # had just deleted, which is the collision the prefix exists to avoid.
    if args.localpart_prefix:
        global GENERATED_PREFIX
        GENERATED_PREFIX = args.localpart_prefix.strip()
        print(f"Generated usernames will be prefixed {GENERATED_PREFIX!r}")

    if args.create_until_full and not args.create_users:
        sys.exit("--create-until-full requires --create-users.")
    if args.create_until_full and args.reset:
        sys.exit("--create-until-full makes no sense with --reset.")
    if args.create_until_full and (args.fit_to_licenses or args.all_users or args.users):
        sys.exit("--create-until-full replaces --users/--all-users/"
                 "--fit-to-licenses -- it generates its own candidates, "
                 "pick one approach.")
    if args.all_users and args.users:
        sys.exit("--all-users and --users are mutually exclusive: "
                 "--all-users already means every existing user.")
    if args.all_users and args.fit_to_licenses:
        sys.exit("--all-users and --fit-to-licenses are mutually exclusive: "
                 "--all-users seeds accounts that already exist; "
                 "--fit-to-licenses creates new ones up to unused seats.")

    if args.create_until_full:
        # Handles both entry-building AND account creation in one branch,
        # unlike every other mode below (which builds `entries` first,
        # then optionally creates them in the shared --create-users block
        # further down): there is no fixed candidate list to build entries
        # from ahead of time here, since candidates are generated one at a
        # time until the API stops accepting them.
        import provision

        admin = os.getenv("SOURCE_ADMIN")
        if not admin:
            sys.exit("SOURCE_ADMIN must be set to a super admin of "
                     f"{settings.source_domain} to create accounts.")
        directory = _build_directory_readwrite(settings, admin)
        existing = _list_users(directory)
        taken = {e.split("@")[0] for e in existing
                if e.endswith("@" + settings.source_domain)}

        def _candidates():
            i = 0
            while True:
                lp = _generated_localpart(i, taken)
                taken.add(lp)
                yield f"{lp}@{settings.source_domain}"
                i += 1

        print(f"\n{len(existing)} account(s) already exist in "
              f"{settings.source_domain}. Creating generated accounts "
              f"until the API refuses one ...")
        res = provision.create_until_full(directory, _candidates())
        print(f"\nCreated {len(res['created'])} new account(s).")
        print(f"Stopped: {res['stopped_reason']}")
        if res.get("unlicensed_removed"):
            print(f"Removed {len(res['unlicensed_removed'])} account(s) that "
                  f"never got a mailbox (lost the licence race at the "
                  f"boundary): {', '.join(res['unlicensed_removed'])}")
        if not res["created"]:
            sys.exit("No new accounts were created; nothing to seed.")
        entries = []
        for i, email in enumerate(res["created"]):
            template = ORG[i % len(ORG)]
            entries.append({
                "local": email.split("@")[0], "email": email,
                "dept": template["dept"], "project": template["project"],
            })
        # Freshly created accounts take a moment before delegation works
        # -- same wait the shared --create-users block below uses.
        print("\nWaiting 20s for new accounts to become usable ...")
        time.sleep(20)
    elif args.cohort:
        import fixtures
        entries = fixtures.entries_from_cohort(fixtures.load_cohort(args.cohort), settings.source_domain)
        print(f"\nCohort {args.cohort}: {len(entries)} user(s).")
    elif args.profile:
        entries = []
    elif args.users:
        locals_ = [u.strip() for u in args.users.split(",")]
        entries = []
        for i, lp in enumerate(locals_):
            template = ORG[i % len(ORG)]
            entries.append({
                "local": lp, "email": f"{lp}@{settings.source_domain}",
                "dept": template["dept"], "project": template["project"],
            })
    elif args.all_users:
        # Explicit ask: fail loudly with the scope to grant, rather than
        # silently seeding the 5-user default -- see
        # discover_tenant_entries()'s docstring for why this differs from
        # the default (no-flag) path below.
        admin = os.getenv("SOURCE_ADMIN")
        if not admin:
            sys.exit("SOURCE_ADMIN must be set to a super admin of "
                     f"{settings.source_domain} to read the tenant's user list.")
        directory = build_directory_readonly(settings, admin)
        try:
            existing = _list_users(directory)
        except Exception as exc:  # noqa: BLE001
            sys.exit(f"REFUSING --all-users: could not read the directory "
                     f"({exc}). Grant this scope to SEED_SA_KEY's client ID "
                     f"in {settings.source_domain} (Admin Console > API "
                     f"controls > Domain-wide delegation), then re-run:\n"
                     f"    {DIRECTORY_READONLY_SCOPE}")
        entries = entries_from_existing_users(existing, settings.source_domain)
        if not entries:
            sys.exit(f"REFUSING --all-users: the directory returned no users "
                     f"in {settings.source_domain}.")
        print(f"\n--all-users: found {len(entries)} existing user(s) in "
              f"{settings.source_domain}; seeding all of them.")
    else:
        # Default: check every account the tenant actually has, not the
        # fixed 5 -- with a graceful, clearly-explained fallback to the
        # 5-user default when discovery cannot run (see
        # discover_tenant_entries()'s docstring).
        entries, warning = discover_tenant_entries(settings)
        if warning:
            print(f"\nNote: {warning}")
        else:
            print(f"\nFound {len(entries)} existing user(s) in "
                  f"{settings.source_domain}; seeding all of them.")
    if profile_plans is not None:
        import profile_plan
        profile_ctx["sharing"] = profile_plan.sharing(profile_plans, args.seed)
        entries = entries + _profile_entries(profile_plans, settings.source_domain, profile_ctx["sharing"])
    all_users = [e["email"] for e in entries]
    if args.cohort and args.users:
        # --users narrows a cohort to these members; their peers stay the whole cohort.
        entries = _narrow_cohort_entries(entries, args.cohort, args.users,
                                         profile_mode=bool(args.profile))
        if not args.profile:
            print(f"  narrowed to {len(entries)} of the cohort: {', '.join(e['local'] for e in entries)}")
    # Named, not skipped: a protected user (another account's real data) is never a seed's user or peer.
    named = sorted(set(all_users) - _unprotected(all_users))
    if named:
        sys.exit(f"REFUSING: {', '.join(named)}: " + _protected_reason(named[0]))

    # --- Optionally create the accounts first ----------------------------
    # --create-until-full already created its accounts (and built `entries`
    # from exactly what succeeded) in its own branch above -- this block is
    # the shared path for the other create-first modes only.
    if args.create_users and not args.reset and not args.create_until_full:
        import provision

        admin = os.getenv("SOURCE_ADMIN")
        if not admin:
            sys.exit("SOURCE_ADMIN must be set to a super admin of "
                     f"{settings.source_domain} to create accounts.")
        directory = _build_directory_readwrite(settings, admin)

        if args.fit_to_licenses:
            existing = _list_users(directory)
            try:
                seats = seat_report(settings)
            except Exception as exc:  # noqa: BLE001
                print(f"REFUSING --fit-to-licenses: could not read licence "
                      f"usage ({exc}).")
                print(f"Grant this scope to SEED_SA_KEY's client ID in "
                      f"{settings.source_domain} (Admin Console > API "
                      f"controls > Domain-wide delegation), then re-run:")
                print(f"    {REPORTS_SCOPE}")
                return 1
            print(f"\nLicence usage: {seats['total']} total, "
                  f"{seats['used']} used, {seats['available']} available")
            entries = fit_entries(entries, seats["available"], existing,
                                  settings.source_domain)
            all_users = [e["email"] for e in entries]
            if not all_users:
                print("No users to seed: the tenant has no free licences "
                      "and none of the requested users already exist.")
                return 1
            present = len(existing & set(all_users))
            print(f"  users to seed: {len(all_users)} "
                  f"({present} already exist, "
                  f"{len(all_users) - present} new)")

        print(f"\nEnsuring {len(all_users)} account(s) exist in "
              f"{settings.source_domain} ...")
        res = provision.ensure_users(directory, all_users)
        provision.report(res)
        if res["failed"]:
            sys.exit("Some accounts could not be created; not seeding.")
        # Freshly created accounts take a moment before delegation works.
        print("\nWaiting 20s for new accounts to become usable ...")
        time.sleep(20)

    # Resolve the pool size before either branch. --workers 0 means "size it
    # to this machine"; the reset path used to run before that resolution and
    # died with max_workers must be greater than 0.
    if not args.workers:
        try:
            import resources
            rec = resources.recommend()
            args.workers = rec["seed_workers"]
            print(f"Workers: {args.workers} "
                  f"({rec.get('seed_reason') or rec['reason']})")
        except Exception:  # noqa: BLE001
            args.workers = 3

    # A percentage needs something to be a percentage OF: each account's own
    # share, read once from its licence (see top_up_storage()).
    shares = account_shares(settings, all_users) if (args.fill_until_full or args.trim_filler) else {}

    # --- Trim filler -------------------------------------------------------
    if args.trim_filler:
        mode = "DELETING" if args.trim_apply else "PREVIEW -- nothing is deleted"
        print(f"\nTrimming filler back to each account's own storage share for "
              f"{len(all_users)} user(s) [{mode}] ...", flush=True)
        stop_beat = threading.Event()
        done = 0
        over = files = freed = 0

        def _heartbeat() -> None:
            waited = 0.0
            while not stop_beat.wait(HEARTBEAT_EVERY_SEC):
                waited += HEARTBEAT_EVERY_SEC
                print(f"  ... still trimming: {done}/{len(all_users)} users done "
                      f"after {int(waited) // 60}m{int(waited) % 60:02d}s"
                      + trim_progress_line(), flush=True)

        threading.Thread(target=_heartbeat, daemon=True).start()
        try:
            with futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
                jobs = {pool.submit(trim_one_user, settings, u, shares.get(u.lower()),
                                    args.trim_apply): u for u in all_users}
                for fut in futures.as_completed(jobs):
                    done += 1
                    try:
                        r = fut.result()["trim"]
                    except Exception as exc:  # noqa: BLE001
                        print(f"  [{done}/{len(all_users)}] ! {jobs[fut]} FAILED: {exc}", flush=True)
                        continue
                    if r["excess_bytes"]:
                        over += 1
                    files += r["files"] if args.trim_apply else r["planned_files"]
                    freed += r["bytes"] if args.trim_apply else r["planned_bytes"]
                    print(f"  [{done}/{len(all_users)}] {jobs[fut]} done", flush=True)
        finally:
            stop_beat.set()
        verb = "Deleted" if args.trim_apply else "Would delete"
        print(f"\n{over} account(s) over their share. {verb} {files:,} filler "
              f"file(s), {freed / 2**30:,.1f} GB.", flush=True)
        if not args.trim_apply:
            print("Preview only -- nothing was deleted.", flush=True)
        return 0

    # --- Top-up only -------------------------------------------------------
    if args.top_up_only:
        target_desc = (f"{args.fill_percent:.0f}% of each account's own "
                       "storage share" if fill_target is None
                       else f"{fill_target:.1f} GB each")
        print(f"\nTopping up storage for {len(all_users)} user(s) toward "
             f"{target_desc} ...")
        # pool.map() waited for EVERY user before printing anything at all --
        # top_up_one_user's own per-user line was real, it just never
        # reached the log until the whole run finished. Live: "fill until
        # full" against a real account limit is genuinely slow (each user
        # may need tens of GB of filler upload, not the few files a fixed
        # small target needs), and a Jobs-tab card watching this sat at
        # "0 / 300, --" for 90 minutes of real, working CPU time with
        # nothing to show for it. as_completed() + the same heartbeat the
        # main seeding pass already prints gives it the same visibility.
        stop_beat = threading.Event()
        beat_done = 0

        def _heartbeat() -> None:
            waited = 0.0
            while not stop_beat.wait(HEARTBEAT_EVERY_SEC):
                waited += HEARTBEAT_EVERY_SEC
                print(f"  ... still topping up: {beat_done}/{len(all_users)} "
                     f"users done after {int(waited) // 60}m"
                     f"{int(waited) % 60:02d}s "
                     f"({min(args.workers, len(all_users) - beat_done)} in flight)"
                     + fill_progress_line() + _throttle_note(), flush=True)

        threading.Thread(target=_heartbeat, daemon=True).start()
        _fill_totals["users_total"] = len(all_users)
        try:
            with futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
                jobs = {pool.submit(top_up_one_user, settings, u, fill_target,
                                    args.fill_percent, shares.get(u.lower())): u
                       for u in all_users}
                for fut in futures.as_completed(jobs):
                    beat_done += 1
                    _fill_note(user=jobs[fut])
                    try:
                        fut.result()
                    except Exception as exc:  # noqa: BLE001
                        print(f"  ! {jobs[fut]} FAILED: {exc}", flush=True)
        finally:
            stop_beat.set()
        print(f"\nTopped up {beat_done}/{len(all_users)} user(s).")
        return 0

    # --- Reset -----------------------------------------------------------
    if args.reset:
        print("Reset only -- this deletes seeded data and does NOT seed. "
              "Run again without reset to put fresh data back.")
        print("About to DELETE all Drive files, mail, events and Chat for:")
        for u in all_users:
            print(f"    {u}")
        # --yes satisfies this because --confirm-domain is already a typed
        # match against SOURCE_DOMAIN, checked by assert_sandbox before we get
        # here. Without this, an unattended reset blocks forever on input()
        # with no terminal to type into -- and a hung wipe looks identical to
        # a slow one.
        if not args.yes:
            if input("Type the domain to confirm: ").strip() != settings.source_domain:
                print("Aborted.")
                return 1
        else:
            print(f"  (--yes, and --confirm-domain already matched "
                  f"{settings.source_domain})")
        # as_completed, not pool.map: map yields in SUBMISSION order, so a
        # slow first user holds back every line behind it. Resetting 201
        # users printed nothing at all for fifteen minutes while it was
        # working normally -- from the UI that is indistinguishable from a
        # wedged job, which is the failure this whole progress surface
        # exists to tell apart.
        done = 0
        # as_completed fixed the ORDER of the output; it did not fix the
        # silence before the first user finishes. Deleting one mailbox is a
        # few hundred serial Gmail calls, so with 201 users the log stayed
        # on its preamble for twelve minutes while every worker was busy --
        # and "busy" and "wedged" look identical from the page. Confirmed
        # live with py-spy: all 18 workers inside reset_gmail, 56 open
        # connections, 472 CPU ticks in 15s, and nothing on screen.
        #
        # A heartbeat says which it is without waiting for a completion.
        # Daemon thread so it can never hold the run open.
        stop_beat = threading.Event()

        def _heartbeat() -> None:
            waited = 0.0
            while not stop_beat.wait(HEARTBEAT_EVERY_SEC):
                waited += HEARTBEAT_EVERY_SEC
                print(f"  ... still deleting: {done}/{len(all_users)} users "
                      f"done after {int(waited) // 60}m{int(waited) % 60:02d}s "
                      f"({args.workers} in parallel)", flush=True)

        threading.Thread(target=_heartbeat, daemon=True).start()
        with futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            pending = {pool.submit(reset_one_user, settings, u): u
                       for u in all_users}
            for fut in futures.as_completed(pending):
                done += 1
                user = pending[fut]
                try:
                    r = fut.result()
                except Exception as exc:  # noqa: BLE001
                    # One user's reset failing must not abandon the other
                    # 200 -- and the run has to say which one.
                    print(f"  [{done}/{len(all_users)}] {user}: FAILED {exc!r}")
                    continue
                print(f"  [{done}/{len(all_users)}] {r['user']}: "
                      f"{r['drive']} files, {r['gmail']} messages, "
                      f"{r['calendar']} events, {r['chat']} chat spaces, "
                      f"{r['contacts']} contacts, "
                      f"{r['tasks']} task list(s) deleted")
        stop_beat.set()
        # Groups last: they are tenant-level, so one call rather than one
        # per user, and deleting them before the members' own accounts are
        # cleared would only make the per-user work noisier.
        # Groups and the manifest belong to the whole tenant. A reset of named
        # users leaves them: live, a one-user wipe deleted the tenant's 4 seeded
        # groups out from under every other user's group-typed shares.
        if args.users:
            print("  groups and the seed manifest kept: they belong to the whole "
                  "tenant, and this reset named its users")
            return 0
        admin = os.getenv("SOURCE_ADMIN") or settings.source_admin
        if admin:
            try:
                gone = reset_groups(build_directory_groups(settings, admin),
                                    settings, prefix=GENERATED_PREFIX)
                print(f"  groups deleted: {gone}")
            except Exception as exc:  # noqa: BLE001 - never fail a wipe here
                print(f"  ! groups: {str(exc)[:120]}")
        else:
            print("  ! groups: SOURCE_ADMIN not set, groups left in place")
        for f in (args.manifest,):
            if os.path.exists(f):
                os.remove(f)
        return 0

    # --- Seed ------------------------------------------------------------
    cfg = SCALES[args.scale]
    mail_count = args.mail if args.mail is not None else cfg["per_leaf"] * 12
    event_count = args.events if args.events is not None else cfg["per_leaf"] * 4

    print(f"\nSeeding {len(entries)} users in {settings.source_domain} "
          f"at scale '{args.scale}'")
    print(f"  external collaborator: {args.external_email}")
    print(f"  ~{mail_count} messages and ~{event_count} events per user")

    # Rough forecast so nobody starts a 'huge' run expecting it to take a
    # minute.
    #
    # The figure this multiplies by is the whole forecast, so it is worth
    # saying where it comes from. It was 7 writes/sec/user, which produced
    # an estimate of 218 minutes for 201 users at 'huge'. Measured on that
    # exact run:
    #
    #     51 users seeded in 181 minutes at 29 parallel workers
    #     -> 112 minutes of worker time per user
    #     -> 13,240 writes / 6,720 s  =  ~2.0 writes/sec/user
    #
    # a 3.3x miss, which is the difference between "start it after lunch"
    # and "this finishes tomorrow". 7 was plausibly right for a small scale
    # where most writes are small files; it is not what a tenant sustains
    # under a corpus this size.
    #
    # Overridable because it is a property of the tenant and the day, not of
    # this code: a quieter tenant, a smaller scale or a raised quota all move
    # it, and a number baked in here goes stale next to the comment that
    # explains it.
    writes_per_sec = float(os.getenv("SEED_WRITES_PER_SEC_PER_USER", "2.0"))
    est_files = cfg["per_leaf"] * 60 + cfg["archive_years"] * 4 * (
        cfg["per_leaf"] // 3 or 1)
    # `wide` is 3,000 files at this scale and it is built in
    # _build_edge_cases, which by default runs for the FIRST user only. It
    # was inside the per-user term, so the estimate charged 199 people for
    # files they never receive -- 597,000 phantom writes, a third of the
    # whole figure. Added once, where it is actually created.
    est_calls = ((est_files + mail_count + event_count) * len(entries)
                 + cfg["wide"])
    # This is still a rough number, and knowingly so. Measured live on a
    # 200-user `huge` run: a user finished in 3,980-4,579s having written
    # 2,273 files, 55 folders, 116 comments, 1,445 messages, 4 drafts and
    # 482 events -- about 4,400 items at 1.0 write/sec, against the 8,320
    # files and 2.0 writes/sec assumed here. The two errors point in
    # opposite directions and largely cancel (9.5h estimated against 8.1h
    # observed), which is why correcting only one of them makes this
    # WORSE, not better: dropping the rate to the measured 1.0 without
    # also fixing the file count gives 19h.
    #
    # Getting it exactly right means deriving the file count from the same
    # branches CorpusBuilder walks, which is how this drifted in the first
    # place. The run supersedes it anyway -- the dashboard's observed ETA
    # is measured from real completions and replaces this within the hour.
    est_min = est_calls / (min(args.workers, len(entries)) * writes_per_sec) / 60
    est_h, est_m = divmod(int(est_min), 60)
    pretty = f"{est_h}h {est_m}m" if est_h else f"{est_m} minute(s)"
    print(f"  estimated ~{est_calls:,} API writes, roughly {pretty} "
          f"at {args.workers} parallel users "
          f"({writes_per_sec:g} writes/sec/user)\n")
    if est_min > 5 and not args.yes and profile_plans is None:     # a profile run printed its own, from rates
        if input("This is a long run. Continue? [y/N] ").strip().lower() != "y":
            print("Aborted.")
            return 1

    # Groups first, and once for the tenant. Every group-typed Drive ACL
    # below needs the address to already exist -- Drive rejects a grant to
    # an address it cannot resolve, which would read as a sharing failure
    # rather than the ordering requirement it is. The same ordering the
    # migration itself needs: groups before ACLs.
    group_emails: list[str] = []
    if args.groups:
        admin = os.getenv("SOURCE_ADMIN") or settings.source_admin
        if not admin:
            print("  ! --groups needs SOURCE_ADMIN (a super admin) -- skipping")
        else:
            try:
                gm = seed_groups(build_directory_groups(settings, admin),
                                 settings, all_users, args.external_email,
                                 prefix=GENERATED_PREFIX)
                group_emails = [f"{GENERATED_PREFIX}{n}@{settings.source_domain}"
                                for n in ("all-staff", "engineering",
                                          "leads", "partners")]
                print(f"  groups: {gm['groups']} created, {gm['members']} "
                      f"member(s), {gm['nested']} nested"
                      + (f", {gm['member_failures']} member(s) FAILED"
                         if gm["member_failures"] else "")
                      + (f" -- {gm['note']}" if gm["note"] else ""))
                for note in gm["member_notes"]:
                    print(f"    ! {note}")
            except Exception as exc:  # noqa: BLE001 - never fatal to a seed
                print(f"  ! groups: {str(exc)[:140]}")

    if profile_plans is not None:
        import profile_seed
        pool_user = args.pool_user or os.getenv("SOURCE_ADMIN") or settings.source_admin
        print(f"\nPool: uploading unique files once as {pool_user} (the only Drive bytes that cross this box) ...", flush=True)
        pool = profile_seed.build_pool(sys.modules[__name__], settings, pool_user, profile_ctx["mix"],
                                       int(args.pool_gb * 1e9), profile_ctx["cap"], share_domain=not args.solo)
        print(f"  pool: {len(pool['ids'])} files, {pool['bytes'] / 1e6:,.0f} MB, {pool['uploaded'] / 1e6:,.0f} MB sent now, "
              f"largest {pool['largest'] / 1e6:,.0f} MB", flush=True)
        for e in entries:
            if e.get("plan"):
                e["pool"], e["msg_bytes"] = pool, profile_ctx["msg_bytes"]
        if not args.solo:     # before any user's mail, so link mail names real colleagues' and shared-drive files
            print("\nSharing: department groups and folders, shared drives, the shared mailbox ...", flush=True)
            sharing = profile_seed.seed_sharing(sys.modules[__name__], settings, entries, pool, args.external_email,
                                                profile_ctx["sharing"], os.getenv("SOURCE_ADMIN") or settings.source_admin)
            print(f"  {sharing['groups']} department group(s) ({sharing['group_members']} members), {sharing['dept_files']} "
                  f"department file(s) ({sharing['dept_grants']} group grant(s)), {sharing['drives']} shared drive(s) "
                  f"({sharing['drive_members']} members), shared mailbox {sharing['mailbox'] or '-'} "
                  f"({sharing['readers']} reader(s) added)")
            for note in sharing["notes"]:
                print(f"    ! {note}")
            for e in entries:
                if e.get("plan"):
                    e["share"] = sharing["per_user"].get(e["email"], {})

    t0 = time.time()
    _SEED_RUN = {
        "kind": "seed", "pid": os.getpid(),
        "started_at": datetime.fromtimestamp(t0, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "started_epoch": t0, "source_domain": settings.source_domain, "target_domain": None,
    }
    results = []
    # The same silence the reset path already fixed, in the half that runs
    # far longer. Seeding one user at scale 'huge' takes about an hour
    # (measured: 3573.9s, 3834.1s), so with 30 workers NOTHING is printed
    # between the last "starting" line and the first "done in" -- for an
    # hour. Live, an operator watched 31 minutes of 0% with no ETA and no
    # output, and asked whether it was stuck. Busy and wedged look identical
    # from the page; only a heartbeat tells them apart.
    #
    # Deliberately not a percentage: a user is not partly seeded as far as
    # anything downstream can measure, and inventing a fraction from elapsed
    # time would be a guess wearing a progress bar. It says what is true --
    # how many are finished, how many are in flight, how long it has been --
    # and, while a user is in flight, the two real counters it has: calls made
    # so far, and during a fill, GB uploaded of GB planned. A one-user seed sat
    # at "0/1 users" for all 38 minutes of a 30 GB run without them.
    stop_beat = threading.Event()
    beat_done = 0

    def _heartbeat() -> None:
        waited = 0.0
        while not stop_beat.wait(HEARTBEAT_EVERY_SEC):
            waited += HEARTBEAT_EVERY_SEC
            print(f"  ... still seeding: {beat_done}/{len(entries)} users "
                  f"done after {int(waited) // 60}m{int(waited) % 60:02d}s "
                  f"({min(args.workers, len(entries) - beat_done)} in flight)"
                  f"{_throttle_note()}{content_progress_line()}{fill_progress_line()}",
                  flush=True)
            _save_seed_metrics(settings)

    threading.Thread(target=_heartbeat, daemon=True).start()
    _steps["per_user"] = len([s for s in SEEDABLE if only is None or s in only])
    _steps["users"] = len(entries)
    if args.target_gb_per_user or args.fill_until_full:
        _fill_totals["users_total"] = len(entries)
    def _seed_tracked(entry, index):
        import metrics
        metrics.METRICS.worker_started(args.workers)
        try:
            return seed_one_user(
                settings, entry, all_users, args.external_email,
                args.scale, mail_count, event_count,
                args.edge_cases == "all" or (args.edge_cases == "first" and index == 0),
                args.target_gb_per_user,
                group_emails,
                only,
                args.reseed,
                args.fill_until_full,
                args.fill_percent,
                shares.get(entry["email"].lower()),
            )
        finally:
            metrics.METRICS.worker_finished()

    with futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        jobs = {pool.submit(_seed_tracked, e, i): e["email"]
                for i, e in enumerate(entries)}
        for fut in futures.as_completed(jobs):
            beat_done += 1
            _content_settle(jobs[fut])
            if _fill_totals["users_total"]:
                _fill_note(user=jobs[fut])      # a user that died before its fill
            try:
                results.append(fut.result())
                _record_inventory(args, results[-1])
            except Exception as exc:  # noqa: BLE001
                # The traceback, not just the message. A worker that dies
                # inside a pool loses its stack unless it is printed here,
                # and "list index out of range" with no frame is not
                # something anyone can act on -- it cost a whole live seed
                # run to learn only that much.
                print(f"  ! {jobs[fut]} FAILED: {exc}")
                for line in traceback.format_exception(
                        type(exc), exc, exc.__traceback__)[-6:]:
                    for sub in line.rstrip().splitlines():
                        print(f"      {sub}")
                results.append({"user": jobs[fut], "error": str(exc)})
    stop_beat.set()
    _save_seed_metrics(settings)
    try:
        import metrics

        print("\nAPI behaviour over the whole run:")
        print(metrics.METRICS.report())
    except Exception as exc:      # noqa: BLE001 - a report must not fail a seed
        print(f"  (no API metrics: {exc})")

    ok = [r for r in results if "error" not in r]

    # .get() throughout. A --only run leaves the services it skipped with no
    # counters at all, and a KeyError here would lose the manifest for a run
    # whose work is already done -- the same failure the per-user summary
    # line had. A skipped service contributes nothing, which is the truth.
    def _sum(service: str, key: str, default=0) -> int:
        return sum(r.get(service, {}).get(key, default) for r in ok)

    def _grants(kind: str) -> int:
        return sum(r.get("drive", {}).get("grants", {}).get(kind, 0) for r in ok)

    totals = {
        "users": len(ok),
        "owned_files": _sum("drive", "total_files"),
        "folders": _sum("drive", "folders"),
        "docs": _sum("drive", "docs"),
        "sheets": _sum("drive", "sheets"),
        "slides": _sum("drive", "slides"),
        "binaries": _sum("drive", "binaries"),
        "shortcuts": _sum("drive", "shortcuts"),
        "messages": _sum("gmail", "messages"),
        "drafts": _sum("gmail", "drafts"),
        "vacation_responders": _sum("gmail", "vacation"),
        "pop_enabled": _sum("gmail", "pop"),
        "imap_enabled": _sum("gmail", "imap"),
        "forwarding_addresses": _sum("gmail", "forwarding_addresses"),
        "delegates": _sum("gmail", "delegates"),
        "comments": _sum("drive", "comments"),
        "events": _sum("calendar", "events"),
        "secondary_calendars": _sum("calendar", "calendars"),
        "chat_spaces": _sum("chat", "spaces"),
        "chat_messages": _sum("chat", "messages"),
        "contacts": _sum("contacts", "contacts"),
        "tasks": _sum("tasks", "tasks"),
        "filler_files": _sum("storage", "filler_files"),
        "filler_gb": round(_sum("storage", "filler_bytes") / 1e9, 2),
        "grants_user": _grants("user"),
        "grants_domain": _grants("domain"),
        "grants_anyone": _grants("anyone"),
        "grants_external": _grants("external"),
    }
    rejected = sorted({x for r in ok
                       for x in r.get("drive", {}).get("grants_rejected", [])})

    manifest = {
        "seeded_at": datetime.now(timezone.utc).isoformat(),
        "domain": settings.source_domain,
        "scale": args.scale,
        "external": args.external_email,
        "users": all_users,
        "totals": totals,
        "grants_rejected": rejected,
        "per_user": results,
        "elapsed_sec": round(time.time() - t0, 1),
    }
    with open(args.manifest, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)

    # Write the identity map so `main.py init-db` can consume it directly.
    with open(args.identities_out, "w", encoding="utf-8") as fh:
        fh.write("source_email,target_email,entity_type\n")
        for e in entries:
            fh.write(f"{e['email']},{e['local']}@{settings.target_domain},user\n")

    # Shared drives, after the per-user seed: their membership list is drawn
    # from the users just created, and a drive-level role granted to an
    # account that does not exist yet is silently dropped by Drive.
    sd_made: dict = {}
    if args.shared_drives > 0:
        import seed_shared_drives
        # Every seeded user, not the first five.
        #
        # This passed entries[:len(ROLES)] -- one member per drive-level
        # role -- so a 200-user tenant produced shared drives with five
        # members. A migration's membership restore was therefore exercised
        # against 5 rows when the real case is hundreds, and per-member
        # failures (unmapped identity, missing target account) could not
        # show up at all at that size.
        members = [e["email"] for e in entries]
        print(f"\nSeeding {args.shared_drives} shared drive(s) across "
              f"{len(members)} member(s), roles cycling through "
              f"{', '.join(seed_shared_drives.ROLES)}")
        try:
            sd_made = seed_shared_drives.seed(
                settings, settings.source_admin, members, args.shared_drives)
        except Exception as exc:      # noqa: BLE001 - the user seed still stands
            # Not fatal: a completed per-user seed is worth keeping and
            # reporting even when the shared-drive extra fails. Reported
            # loudly in the summary rather than swallowed.
            print(f"  ! shared drives failed: {str(exc)[:160]}")
            sd_made = {"error": str(exc)[:160]}
        manifest["shared_drives"] = sd_made
        with open(args.manifest, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=2)

    print(f"\n{'='*66}")
    print(f"Seeded {totals['users']} users in {manifest['elapsed_sec']}s")
    print(f"  OWNED files : {totals['owned_files']:,}  "
          f"(docs {totals['docs']:,}, sheets {totals['sheets']:,}, "
          f"slides {totals['slides']:,}, binaries {totals['binaries']:,})")
    print(f"  Folders     : {totals['folders']:,}")
    # "Emails", not "Messages". Two lines below reports Chat in messages
    # too, and a reader scanning the block cannot tell whether the first
    # number is email alone or a total that includes the second.
    print(f"  Emails      : {totals['messages']:,}  "
          f"(+{totals['drafts']:,} drafts)")
    print(f"  Comments    : {totals['comments']:,}")
    print(f"  Events      : {totals['events']:,}  "
          f"(+{totals['secondary_calendars']:,} secondary calendars)")
    print(f"  Chat        : {totals['chat_messages']:,} messages "
          f"in {totals['chat_spaces']:,} spaces")
    print(f"  ACL grants  : {totals['grants_user']:,} user, "
          f"{totals['grants_domain']:,} domain, "
          f"{totals['grants_external']:,} external, "
          f"{totals['grants_anyone']:,} anyone")
    print(f"  Contacts    : {totals['contacts']:,}")
    print(f"  Tasks       : {totals['tasks']:,}")
    if args.shared_drives > 0:
        if sd_made.get("error"):
            print(f"  SharedDrives: FAILED -- {sd_made['error']}")
        else:
            print(f"  SharedDrives: {len(sd_made.get('drives', [])):,} drive(s), "
                  f"{sd_made.get('folders', 0):,} folder(s), "
                  f"{sd_made.get('files', 0):,} file(s), "
                  f"{sd_made.get('members', 0):,} membership(s)")
    if args.target_gb_per_user or args.fill_until_full:
        target_desc = (f"{args.fill_percent:.0f}% of each account's own share"
                       if args.fill_until_full
                       else f"{args.target_gb_per_user:.1f} GB/user")
        print(f"  Filler      : {totals['filler_files']:,} file(s), "
              f"{totals['filler_gb']:.2f} GB added toward {target_desc}")
    print(f"{'='*66}")
    print(f"Manifest   -> {args.manifest}")
    print(f"Identities -> {args.identities_out}")

    if rejected:
        print(f"\nNOTE: the tenant rejected some grants: {rejected}")
        print("That is a real finding. Check Admin Console > Drive > Sharing "
              "settings before blaming the migration for missing permissions.")

    print("\nBy hand before rehearsing:")
    print("  1. Open 'Weekly team sync' in the Calendar UI and move ONE "
          "instance (the API cannot cleanly seed a recurrence exception).")
    print("  2. Create one Google Form, to confirm it is skipped not crashed.")
    print("\nNext:")
    print(f"  python main.py init-db --identities {args.identities_out}")
    print("  python tools/rehearsal.py")

    # A run that seeded nobody is a failure, and it has to say so in the exit
    # code. It previously returned 0 whatever happened: five users timing out
    # for thirty minutes rendered in the web UI as a green "exit 0" beside a
    # run that had accomplished precisely nothing.
    attempted = len(entries)
    seeded = totals["users"]
    if seeded == 0:
        print(f"\nFAILED: 0 of {attempted} users seeded. Nothing was written.")
        return 1
    if seeded < attempted:
        print(f"\nPARTIAL: {seeded} of {attempted} users seeded; "
              f"{attempted - seeded} failed (see the '!' lines above).")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
