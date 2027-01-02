"""
main.py
=======
Module 5 orchestration + CLI entry point.

Concurrency model
-----------------
Parallelism is applied **across users**, not within a user. This is deliberate:
Google's binding quotas (Drive queries/min/user, Gmail units/sec/user, and the
750 GB/day upload cap) are all *per-user*. Ten threads on one mailbox spend
most of their life in exponential backoff; ten threads on ten mailboxes run at
close to ten times the throughput.

Each worker thread owns:
  * its own `googleapiclient` service objects (httplib2 is not thread-safe),
  * its own `sqlite3` connection (handed out by `MigrationDB`),
  * its own token buckets and quota guard.

Failure isolation: one user blowing up must never abort the batch. Every
worker is wrapped, and per-user status lands in `identity_map.status` so the
next run resumes exactly where this one stopped.

Usage
-----
    python main.py init-db --identities users.csv
    python main.py preflight
    python main.py discover
    python main.py migrate --services drive,gmail,calendar
    python main.py delta   --services drive,gmail --days 2
    python main.py report
"""

from __future__ import annotations

import argparse
import concurrent.futures as futures
import failpoints
import json
import logging
import contextlib
import os
import signal
import sys
import queue
import threading
import time
from datetime import datetime, timedelta, timezone

# Run as a script this module is __main__, and `import main` anywhere else
# (resilience.shutdown_requested, repair, mirror) loaded a SECOND copy whose
# SHUTDOWN nothing ever set -- so every engine's per-item Stop check read that
# copy and never fired. Live, a stopped Drive pass copied 1,115 more files in
# 11 minutes and ran on until its user's whole Drive was done. One module, one flag.
if __name__ == "__main__":
    sys.modules["main"] = sys.modules["__main__"]

from auth import AuthManager, list_domain_users
from calendar_engine import CalendarMigrator
from chat_engine import ChatMigrator
from contacts_engine import ContactsMigrator
import memtrace
import progress
import run_phases
import user_claims
import config
from config import Settings
from db import MigrationDB, begun, let_go, mail_account, not_there
from discovery import print_report, scan_user
from drive_engine import DriveMigrator
from gmail_engine import GmailMigrator
from tasks_engine import TasksMigrator
from keep_engine import KeepMigrator
from resilience import DailyQuotaGuard, QuotaExhausted
from resources import cached_probe, pressure_severe
from verification_reads import NO_TASKS, no_service, off_there, status_of

log = logging.getLogger("migrate")

# Cooperative shutdown flag, flipped by SIGINT/SIGTERM.
SHUTDOWN = threading.Event()


class _VerifyQueue:
    """Users verified as they finish, on two threads of their own: a check reads both tenants
    for minutes and must never hold a migration worker. Daemon threads -- a Stop must not wait
    on one; a check that dies with the process just leaves that user's last verdict standing."""

    def __init__(self, workers: int = 2):
        self._q: queue.Queue = queue.Queue()
        self._workers = workers
        self._started = False
        self._pending = 0
        self._lock = threading.Lock()

    def submit(self, fn, *args) -> None:
        with self._lock:
            self._pending += 1
            if not self._started:
                self._started = True
                for i in range(self._workers):
                    threading.Thread(target=self._loop, name=f"verify-{i}", daemon=True).start()
        self._q.put((fn, args))

    def _loop(self) -> None:
        while True:
            fn, args = self._q.get()
            try:
                fn(*args)
            except Exception:      # noqa: BLE001 - verify_user already swallows; this is the last net
                log.exception("verification worker")
            except BaseException as exc:      # noqa: BLE001
                # A cooperative Stop reaches a check as VerificationCancelled (a BaseException on
                # purpose, so per-item collectors cannot swallow it). Left uncaught here it killed
                # the worker and printed "Exception in thread verify-0" with a full traceback every
                # time anyone pressed Stop (account 3, 2026-11-02): a normal stop reads as a crash.
                if type(exc).__name__ != "VerificationCancelled":
                    raise
                log.info("verification stopped by operator")
            finally:
                with self._lock:
                    self._pending -= 1

    def drain(self, stopped) -> int:
        """Wait for every check queued so far; a Stop abandons the ones not yet started.
        Returns how many were still outstanding when it gave up (0 = all finished)."""
        while True:
            with self._lock:
                left = self._pending
            if not left:
                return 0
            if stopped():
                return left
            time.sleep(1)


VERIFY = _VerifyQueue()

# Memory watchdog's own pause flag. Distinct from SHUTDOWN so an exit caused by
# sustained memory pressure can be reported (and code-pathed) separately from
# an operator's Ctrl-C, which also sets SHUTDOWN.
MEMORY_PAUSE = threading.Event()

# Exit code for a run stopped by memory pressure. 0 is success, 1 is a reported
# error, 2 is argparse usage -- 3 is the first free slot.
EXIT_PAUSED = 3

# Watchdog cadence: poll a cached probe every 2 s and require 3 consecutive
# severe samples (~6 s) before draining, so one transient stall never pauses a
# migration. While draining, remind the operator every 5 minutes.
WATCHDOG_POLL_SEC = 2.0
WATCHDOG_SUSTAINED_SAMPLES = 3
MEMORY_REMINDER_SEC = 300.0


def setup_logging(settings: Settings) -> None:
    fmt = "%(asctime)s %(levelname)-7s [%(threadName)-14s] %(name)s: %(message)s"
    # stderr, not stdout: `scope --format json`/`--format markdown` and any
    # future machine-readable output must be pipeable without log noise mixed in.
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if settings.log_file:
        os.makedirs(os.path.dirname(os.path.abspath(settings.log_file)) or ".",
                    exist_ok=True)
        handlers.append(logging.FileHandler(settings.log_file, encoding="utf-8"))
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format=fmt, handlers=handlers,
    )
    # The discovery-cache warning from googleapiclient is noise; silence it.
    logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)
    logging.getLogger("googleapiclient.http").setLevel(logging.WARNING)


def _install_signal_handlers() -> None:
    def handler(signum, _frame):
        log.warning("signal %s received — finishing in-flight items then "
                    "stopping. Re-run to resume.", signum)
        SHUTDOWN.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handler)
        except (ValueError, AttributeError):
            pass  # not in main thread / unsupported platform


# ======================================================================
# Per-user worker
# ======================================================================
# Google says "failedPrecondition ... Mail service not enabled" for an
# account that has no Workspace licence. Nothing in that sentence contains
# the word licence, so it reads like a service outage or a scope problem --
# and it is neither. Seen live on both tenants at once: 201 accounts, 200
# licences, one unlicensed account on each side. Two users failed with an
# HTTP 400 that named no cause anyone could act on.
_NO_MAILBOX = ("mail service not enabled", "failedprecondition")
# Calendar's word for it, and for a Calendar switched off for that person: 403 notACalendarUser (lesson 313).
_NO_CALENDAR = ("must be signed up for google calendar",)

# The SAME root cause, seen from Drive instead of Gmail. An account with no
# Workspace licence has no Drive either, and drive/v3/files/root answers 401
# "Active session is invalid. Error code: 4" -- which names no cause at all.
#
# Drive runs before Gmail in migrate_user, so for an unlicensed account this
# is the signature that actually occurs; _NO_MAILBOX describes a symptom the
# run never reaches. Confirmed live: seeduser382 failed this way in two
# separate migrations and was reported FAILED both times, while the
# Licensing API answered HTTP 412 "There aren't enough available licenses"
# for a tenant holding 201 accounts against 200 seats.
#
# "Active session is invalid" alone is NOT enough: resilience.py retries it
# precisely because a freshly-provisioned account says the same thing for a
# minute or two. Only a version that outlived every retry is a candidate,
# and even then it is a candidate -- a revoked delegation reads identically,
# which is why the licence is checked rather than assumed.
_MAYBE_UNLICENSED = ("exhausted", "retries", "active session is invalid")

# A third signature for the same root cause, one step earlier: an account
# that was never created at all. _ensure_target_accounts auto-provisions a
# missing target user before migrating into it, but that can itself fail --
# most often because the target's Workspace plan is out of licensed seats,
# which Google refuses with "Domain user limit reached" during creation.
# Whatever tries to impersonate that address afterwards gets invalid_grant
# from Google's OAuth layer before Drive or Gmail are ever reached: the
# subject itself does not exist, so no scope, retry or code change here
# reaches it. Confirmed live: 99 of 300 target accounts on one tenant hit
# the licence ceiling during auto-provisioning, and every one of them then
# failed migration with exactly this message, reported as a generic FAILED
# with nothing connecting it back to the licence problem that caused it.
_NO_TARGET_ACCOUNT = ("invalid_grant", "invalid email or user id")

def _licence_of(settings, source_user: str) -> tuple[str | None, str]:
    """That user's licence SKU, or None if they have none. ("", reason) when
    the question could not be answered -- never guessed at."""
    try:
        import tenant_inventory
        by_email, err = tenant_inventory.licenses(settings, "source")
    except Exception as exc:      # noqa: BLE001 - diagnosis must not throw
        return "", f"could not read licences: {str(exc)[:100]}"
    if err:
        return "", err
    return by_email.get(source_user.lower()) or None, ""


# Which ledger item types prove a service actually did something.
_SERVICE_ITEMS = {
    "gmail": ("message", "draft"),
    "drive": ("file", "folder"),
    "calendar": ("event", "calendar"),
    "contacts": ("contact", "other_contact", "contact_group"),
    "tasks": ("task", "task_list"),
    "chat": ("space", "chat_message"),
    "keep": ("keep_note",),
}


def reconcile_service_markers(db, only=None) -> list[tuple]:
    """Re-open services that are marked done but migrated nothing and failed.

    A service marked done is skipped forever, so a bug that failed one
    outright made itself permanent -- the fix could never be applied because
    the user was never looked at again. That is fixed going forward
    (_services_that_succeeded), but ledgers written BEFORE the fix still
    carry the bad markers, and those users are stranded exactly as they were.

    This clears them: a service claiming completion with zero items of its
    own types and at least one failure of its own recorded did not complete. Both
    conditions together, deliberately -- zero items alone is the ordinary
    state of a user with no tasks, and clearing that would re-check every
    empty mailbox on every run forever. Another service's failure is no sign
    either: one file that never came re-opened their empty to-do lists, with
    a warning, in every catch-up (lesson 329).

    Returns what it re-opened, so a run says it rather than silently
    behaving differently from the last one.
    """
    from parity_gate import SERVICE_OF
    reopened: list[tuple] = []
    try:
        rows = [r for r in db.all_identities() if r["entity_type"] == "user"]
    except Exception:      # noqa: BLE001 - never block a migration
        return reopened

    selected = {user.lower() for user in only} if only else None
    for row in rows:
        user = row["source_email"]
        if selected is not None and user.lower() not in selected:
            continue
        try:
            done = db.services_done(user)
            if not done:
                continue
            keep = set(done)
            for svc in done:
                types = _SERVICE_ITEMS.get(svc)
                if not types:
                    continue
                marks = db.conn.execute(
                    "SELECT COUNT(*) n FROM id_mapping WHERE source_user=? "
                    f"AND type IN ({','.join('?' * len(types))})",
                    (user, *types)).fetchone()["n"]
                if marks:
                    continue
                own = [svc, "user", *(t for t, s in SERVICE_OF.items() if s == svc)]
                fails = db.conn.execute(
                    "SELECT COUNT(*) n FROM audit_log WHERE source_user=? "
                    f"AND status='FAILED' AND item_type IN ({','.join('?' * len(own))})",
                    (user, *own)).fetchone()["n"]
                if fails:
                    keep.discard(svc)
                    reopened.append((user, svc))
            if keep != set(done):
                with db.write() as conn:
                    conn.execute(
                        "UPDATE identity_map SET services_done=? "
                        "WHERE source_email=?",
                        (",".join(sorted(keep)), user))
        except Exception:      # noqa: BLE001 - one bad row must not stop the run
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            continue
    return reopened


def _services_that_succeeded(services: dict, there=lambda name: False) -> list[str]:
    """Which services may be recorded as done for this user.

    A service is skipped on the next run once it is marked done, so marking
    one that failed outright makes the failure permanent: the fix can never
    be applied, because the user is never looked at again.

    Confirmed live and immediately: every contact of a canary user failed
    with "Fields with source ids are not allowed", contacts was marked done
    anyway, and re-running after fixing the bug reported "no users to
    process". The data was recoverable; the ledger said otherwise.

    A service that migrated SOMETHING and failed some items still counts as
    done -- the per-item ledger already skips what landed and retries what
    did not, so those users are not stranded. It is the all-or-nothing
    failure that has to stay un-marked.

    `there(name)`: something of theirs is migrated. A run that finds it all there has finished the service too: whose first
    run ended with another service's failure was never marked for their email, and read "not all of their email was migrated"
    once their old account had lost it (lesson 316).
    """
    done = []
    for name, stats in (services or {}).items():
        if not isinstance(stats, dict):
            done.append(name)
            continue
        if stats.get("interrupted"):
            continue
        if stats.get("completion_incomplete") or stats.get("awaiting_dms"):
            continue
        failed = sum(v for k, v in stats.items()
                     if isinstance(v, int) and "fail" in k.lower())
        skipped = sum(v for k, v in stats.items()
                      if isinstance(v, int) and "skip" in k.lower())
        # 'moved' is real data landed on the target -- NOT skipped items.
        # Counting skips as moved is how Chat, which skipped all 398 of its
        # not-a-space entities and copied nothing, came to be listed under
        # "services done" as if it had migrated. It had not.
        moved = sum(v for k, v in stats.items()
                    if isinstance(v, int)
                    and "fail" not in k.lower() and "skip" not in k.lower())
        if moved > 0:
            done.append(name)                 # actually migrated something
        elif failed == 0 and (skipped == 0 or there(name)):
            done.append(name)                 # nothing at all to process, or nothing new
        # else: moved nothing while items were skipped/failed -> not "done",
        # because "done" in the report reads as "migrated", and it did not.
    return done


def _through(engine, stats: dict) -> dict:
    """What an engine did, unless the old account lost the service meanwhile: that is how it ended then (lesson 316)."""
    if getattr(engine, "gone", ""):
        raise RuntimeError(engine.gone)
    return stats


def _service_unreachable(message) -> bool:
    """The source manifest could not READ one service because the account has no access to it -- a
    refusal (HTTP 403 PERMISSION_DENIED, an API or scope not enabled), not a fault in the run.
    Live (account 3, 7 Nov 2026): Chat answered 403 for six users and, read as fatal, took their
    calendar, contacts and tasks down with it (incident #11)."""
    low = str(message).lower()
    return ("permission_denied" in low and status_of(message) == 403) or "has not been used in project" in low \
        or "service_disabled" in low


def is_blocked_externally(exc: Exception) -> bool:
    """Is this obstacle outside the tool's reach entirely?

    Distinguished from a failure because the two need opposite responses: a
    failure is investigated, a block is waited on. Conflating them means a
    list that says "2 failed" every run forever, about something no re-run
    can change -- and a failure count nobody trusts is a failure count
    nobody reads.
    """
    low = str(exc).lower()
    return (all(k in low for k in _NO_MAILBOX)
            or all(k in low for k in _NO_CALENDAR)
            or NO_TASKS in low
            or all(k in low for k in _MAYBE_UNLICENSED)
            or all(k in low for k in _NO_TARGET_ACCOUNT))


def _seat_hint(settings) -> str:
    """When seats are short: the target accounts that hold one without being part of this migration -- a seat to free."""
    if settings is None:
        return ""
    try:
        import tenant_capacity
        held = tenant_capacity.seat_holders_outside_migration(settings)
    except Exception:      # noqa: BLE001 - advice only
        return ""
    if not held:
        return ""
    return (f"\n\nAccounts on the target that hold a seat but are not part of this migration ({len(held)}): "
            f"{', '.join(held[:8])}{'...' if len(held) > 8 else ''}. Renaming one for this user reuses its seat at once; "
            f"deleting one holds the seat about 20 days.")


def explain_user_failure(exc: Exception, source_user: str,
                         target_user: str, settings=None) -> str:
    """Turn an engine exception into something an operator can act on.

    Only rewrites what it recognises. Anything else keeps its original text
    verbatim -- a diagnosis layer that paraphrases errors it does not
    understand is worse than none, because it hides the one detail that
    would have identified them.
    """
    raw = str(exc)
    low = raw.lower()
    if all(k in low for k in _NO_TARGET_ACCOUNT):
        return (f"{raw}\n\nThis means {target_user} does not exist on the "
                f"target at all -- Google refuses to mint a token for a "
                f"subject it does not recognise. Check this run's own log "
                f"for \"could not create {target_user}\": most often the "
                f"target's Workspace plan is out of licensed seats. Buy "
                f"more seats and re-run `provision-users` (or just this "
                f"migration -- it auto-provisions), or accept that this "
                f"user stays on the source until there is room. Nothing "
                f"was migrated for them." + _seat_hint(settings))
    if all(k in low for k in _NO_MAILBOX):
        return (f"{raw}\n\nThis almost always means the account has no "
                f"Workspace licence, so Gmail does not exist for it -- the "
                f"error names no cause, which is why it reads like an "
                f"outage. Check {source_user} and {target_user} in the Admin "
                f"Console under Billing > Licences; assign one and re-run "
                f"this user. Nothing was migrated for them.")
    if all(k in low for k in _MAYBE_UNLICENSED):
        # Ask, rather than assert. This signature has three causes -- no
        # licence, a suspended account, a revoked delegation -- and naming
        # the wrong one sends somebody to the wrong console page.
        sku, why = (_licence_of(settings, source_user) if settings is not None
                    else ("", "no settings available to check"))
        if sku is None:
            return (f"{raw}\n\n{source_user} has NO Workspace licence, so it "
                    f"has no Drive and no Gmail -- which is what this 401 "
                    f"actually means; the error names no cause. Assign a "
                    f"licence in the Admin Console under Billing > Licences "
                    f"and re-run this user. If the tenant is out of seats, "
                    f"the Licensing API refuses with HTTP 412 and a seat has "
                    f"to be bought or freed first. Nothing was migrated.")
        if sku:
            return (f"{raw}\n\n{source_user} DOES hold a licence ({sku}), so "
                    f"this is not the usual unlicensed-account cause. Check "
                    f"whether the account is suspended, or whether domain-wide "
                    f"delegation still covers the Drive scopes.")
        return (f"{raw}\n\nCould not check whether {source_user} holds a "
                f"Workspace licence ({why}), which is the most common cause "
                f"of this error. Check Billing > Licences for that account.")
    return raw


def inline_acceptance_enabled(settings, *, delta=False, track_status=True):
    """Full engine jobs only: a sample or DMS handoff must never expand itself."""
    return (track_status and not delta and getattr(settings,"first_pass_acceptance",False)
            and getattr(settings,"sample_limit",None) is None
            and not getattr(settings,"mail_only_with_links",False))


def migrate_user(auth: AuthManager, db: MigrationDB, settings: Settings,
                 source_user: str, target_user: str, services: set[str],
                 delta: bool, delta_days: int) -> dict:
    """
    Run the requested services for one user pair. Executed inside a worker
    thread; must never raise.
    """
    import people_left
    threading.current_thread().name = source_user.split("@")[0][:14]
    result: dict = {"source": source_user, "target": target_user, "services": {}}
    started = time.time()

    # A dry run must be a true no-op, including against the resume-tracking
    # state -- otherwise running --dry-run before the real migrate (exactly
    # the sequence this tool's own docs recommend) marks every user DONE and
    # the real run then skips all of them as "already done".
    # A SAMPLE run (SAMPLE_LIMIT) is the same: it copied a slice, so it must not mark
    # the user DONE or record any service as done -- the next full migration would
    # skip them as finished and never copy the rest, while every screen said done.
    track_status = not settings.dry_run and getattr(settings, "sample_limit", None) is None

    # Nothing to do is not the same as done. `delta --services all` reached
    # here with the literal service name "all", which matches none of the
    # real ones: every user ran zero services and was then marked DONE on the
    # strength of it, including two whose audit rows still read "exhausted 6
    # retries on HTTP 401". Return before the status is touched at all, so a
    # pass that does no work leaves the ledger exactly as it found it.
    if not (services & set(PER_USER_SERVICES)):
        log.warning("[%s] no runnable service in %s — leaving status "
                    "untouched", source_user, ",".join(sorted(services)) or "-")
        result["status"] = "NOOP"
        result["elapsed_sec"] = 0.0
        return result

    acceptance = None
    acceptance_enabled = inline_acceptance_enabled(settings,delta=delta,track_status=track_status)
    from mail_completion import full_mail_check
    acceptance_services = services if full_mail_check(settings) else services - {"gmail"}
    acceptance_enabled = acceptance_enabled and bool(acceptance_services)
    prior_status = ""
    if track_status:
        row = db.conn.execute(
            "SELECT status FROM identity_map WHERE source_email=?",
            (source_user,)).fetchone()
        prior_status = (row["status"] if row else "") or ""
        db.set_identity_status(source_user, "RUNNING")
    # A Delta reads only the last days of mail and calendar. For a person whose full copy of one never finished it
    # finishes nothing: marked done, the next full run skipped them and their older mail never came (lesson 161). Where
    # Bitport migrates all the mail itself it reads that one whole instead: whoever signed in late, or again, would wait
    # for a person to start a full run for them (lesson 274). Google's import has its own days, so elsewhere it is said.
    unread = ({"gmail", "calendar"} & services) - db.services_done(source_user) if delta and \
        prior_status not in ("DONE", "AWAITING_DMS", "") else set()
    # What their account in the old Workspace did not have the last time takes one light question now, not a minute of tries.
    # Once it is there it is read whole: a catch-up's days leave out what came before or meanwhile (lessons 315, 316).
    off = {s for _, s in not_there(db.conn, source_user)} & services
    still_off = {s for s in off if off_there(auth, source_user, s) is not False}
    whole = (set() if getattr(settings, "mail_only_with_links", False) else unread) | (off - still_off)
    acceptance_services = acceptance_services - still_off
    acceptance_enabled = acceptance_enabled and bool(acceptance_services)
    if delta:
        import account_in_use
        if account_in_use.in_use(auth, db, source_user, target_user):
            settings = account_in_use.careful(settings)      # what they removed or edited there stays (lesson 210)
    quota = DailyQuotaGuard(db, target_user, settings.effective_upload_cap())
    checkpoints = track_status and getattr(settings, "migration_checks_enabled", False)
    if checkpoints:
        from migration_checks import capture_and_save
        capture_and_save(auth, db, source_user, target_user, services, "before")

    def _drive():
        dm = DriveMigrator(auth, db, settings, source_user, target_user, quota)
        # Consolidation: several source users into one target. Nest each
        # one's tree under a folder named for them, or they all mirror into
        # the same My Drive root and interleave with nothing saying which
        # file came from whom.
        if db.sources_for_target(target_user) > 1:
            dm.consolidate_under = source_user
        stats = _through(dm, dm.run(delta=delta))
        if checkpoints and not SHUTDOWN.is_set() and not delta:
            from migration_checks import drive_completion, reopen_missing_mappings
            check = drive_completion(auth, db, settings, source_user, target_user)
            # Mapped copies that are no longer on the target (an account emptied after the ledger
            # was written): Bitport forgets the confirmed-gone mappings and walks the user's Drive
            # once more, so they are copied again instead of being skipped as migrated.
            if check.get("missingItems"):
                reopened = reopen_missing_mappings(db, auth.target_drive(target_user), source_user,
                                                   check["missingItems"])
                if reopened:
                    # A repair Bitport made, not a failure: WARNING, so the operator's stop-on-error
                    # rule and the error watcher do not stop a run for Bitport doing its job.
                    log.warning("[%s] %d mapped Drive item(s) were gone from the target; mappings "
                              "forgotten, copying them again", source_user, reopened)
                    again = DriveMigrator(auth, db, settings, source_user, target_user, quota)
                    if dm.consolidate_under:
                        again.consolidate_under = dm.consolidate_under
                    redo = again.run(delta=delta)
                    stats["recopied_missing"] = reopened
                    stats["files"] = stats.get("files", 0) + redo.get("files", 0)
                    stats["failed"] = stats.get("failed", 0) + redo.get("failed", 0)
                    check = drive_completion(auth, db, settings, source_user, target_user)
            check.pop("missingItems", None)      # ids are for the repair above, not the run log
            stats["coverage_check"] = check
            stats["completion_incomplete"] = not check["complete"]
        return stats

    # A user whose Drive failed earlier in this ordered run: their mail and calendar would
    # go in with every link still naming the source tenant, and an inserted message is
    # skipped by every later pass -- so they wait, failed, for a run where Drive succeeds.
    held = source_user.lower() in {u.lower() for u in os.getenv("DRIVE_FAILED_USERS", "").split(",") if u}

    def _held(service: str) -> None:
        if held:
            raise RuntimeError(f"held: this user's Drive did not migrate in this run, so their "
                               f"{service} would keep links to the source tenant. It runs once "
                               f"Drive succeeds.")

    # Mail can go to its own account (User map); everything else goes to target_user.
    mail_user = mail_account(db, source_user, target_user)

    def _gmail():
        _held("mail")
        gm = GmailMigrator(auth, db, settings, source_user, mail_user)
        stats = _through(gm, gm.run(delta=delta and "gmail" not in whole, since_epoch_days=delta_days,
                                    drive_in_scope="drive" in services))
        # A narrow delta intentionally leaves older mail outside its scope;
        # a full migration must cover every live source ID before completion.
        if (checkpoints or settings.mail_only_with_links) and not SHUTDOWN.is_set() and not delta:
            from migration_checks import mailbox_completion
            check = mailbox_completion(auth, db, settings, source_user, mail_user)
            # Mapped messages gone from the target (a mailbox emptied after the ledger was written):
            # the confirmed-gone mappings are forgotten and the mailbox inserted once more, instead
            # of the user failing the coverage check on every run. Same rule as Drive, above.
            if check.get("missingItems"):
                from migration_checks import reopen_missing_messages
                reopened = reopen_missing_messages(db, auth.target_gmail(mail_user), source_user,
                                                   check["missingItems"])
                if reopened:
                    log.warning("[%s] %d mapped message(s) were gone from the target; mappings "
                                "forgotten, inserting them again", source_user, reopened)
                    again = GmailMigrator(auth, db, settings, source_user, mail_user).run(
                        delta=delta, since_epoch_days=delta_days, drive_in_scope="drive" in services)
                    stats["recopied_missing"] = reopened
                    for k in ("inserted", "failed"):      # a failure of the second pass was counted nowhere
                        stats[k] = stats.get(k, 0) + again.get(k, 0)
                    check = mailbox_completion(auth, db, settings, source_user, mail_user)
            check.pop("missingItems", None)
            stats["coverage_check"] = check
            stats["awaiting_dms"] = check.get("awaitingDms", 0)
            stats["completion_incomplete"] = (not check["complete"] and not check.get("handoffReady")) or bool(stats.get("inline_verification_failed"))
        return stats

    def _calendar():
        _held("calendar")
        updated_min = None
        if delta and "calendar" not in whole:
            updated_min = (
                datetime.now(timezone.utc) - timedelta(days=delta_days)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
        cal = CalendarMigrator(auth, db, settings, source_user, target_user)
        return _through(cal, cal.run(delta=bool(updated_min), updated_min=updated_min))

    # Order matters twice over. Drive first, because Gmail rewrites Drive
    # links through the mappings Drive creates. Chat last, because it is the
    # only pass that can leave a half-built artefact (a space stuck in
    # import mode), so it runs after everything that cannot.
    plan = [
        ("drive", "drive" in services, _drive),
        ("gmail", "gmail" in services, _gmail),
        # DMS moves the mail; the settings still need us. Not in a Drive-only pass: a signature's
        # Drive logo is rewritten against other users' Drive, which an ordered run has by then.
        ("gmail_settings", "gmail" not in services and bool(services - {"drive"})
         and getattr(settings, "gmail_settings_without_mail", False) and settings.migrate_gmail_settings,
         lambda: GmailMigrator(auth, db, settings, source_user, mail_user).run_settings()),
        ("calendar", "calendar" in services, _calendar),
        ("chat", "chat" in services and settings.migrate_chat,
         lambda: ChatMigrator(auth, db, settings, source_user, target_user).run()),
        ("contacts", "contacts" in services and settings.migrate_contacts,
         lambda: ContactsMigrator(auth, db, settings, source_user, target_user).run()),
        ("tasks", "tasks" in services and settings.migrate_tasks,
         lambda: TasksMigrator(auth, db, settings, source_user, target_user).run()),
        ("keep", "keep" in services and settings.migrate_keep,
         lambda: KeepMigrator(auth, db, settings, source_user, target_user).run()),
    ]

    # What the account does not have, and what is actually broken. Kept
    # apart because they need opposite responses, and kept OUT of
    # result["services"] because _services_that_succeeded reads that to
    # decide what may be marked done -- a dict with no counts in it looks
    # like a clean run to that function.
    no_access: dict[str, str] = {s: "not in the old Workspace" for s in still_off}
    off_at_source: set[str] = set(still_off)     # off for this person in the old Workspace, not a licence missing in the new one
    failures: dict[str, str] = {}
    unlicensed = ""      # why nothing more is tried for them: their new account has no licence

    def lacks(name: str) -> bool:
        """Google says that their old account does not have it: on the record from now on, and the rest goes on."""
        if not off_there(auth, source_user, name):
            return False
        some = begun(db.conn, source_user, name)
        no_access[name] = (f"{source_user} has no {people_left.CALLED[name]} in the old Workspace{' any more' if some else ''}: "
                           "no licence there, or it is switched off for them"
                           + ("" if not some else ". What was migrated before stays" if name in db.services_done(source_user)
                              else ". Not all of it was migrated before"))
        db.log_audit(source_user, source_user, name, config.NO_SERVICE, no_access[name])
        let_go(db, source_user, name)
        off_at_source.add(name)
        log.info("[%s] %s; the rest goes on", source_user, no_access[name])
        return True

    try:
        if acceptance_enabled:
            from migration_acceptance import Acceptance, dependency_preflight
            dependencies = dependency_preflight(auth,db,settings,source_user,target_user)
            if dependencies:
                result["dependencyFindings"] = dependencies
            acceptance = Acceptance(auth,db,settings,source_user,target_user,acceptance_services)
            result["acceptanceRunId"] = acceptance.run_id
            if not acceptance.ready():
                unreachable = {s: e for s, e in acceptance.errors.items() if lacks(s) or _service_unreachable(e)}
                if not unreachable or len(unreachable) != len(acceptance.errors):
                    raise RuntimeError("Source manifest could not be completed: "+json.dumps(acceptance.errors))
                # Only services the account cannot reach: skip and record them, migrate the rest.
                for name, why in unreachable.items():
                    if name in no_access:
                        continue
                    no_access[name] = str(why)
                    off_at_source.add(name)
                    log.warning("[%s] no access to %s (%s) — skipping it and continuing with the rest",
                                source_user, name, str(why)[:120])
                    db.log_audit(source_user, source_user, name, "SKIPPED_NO_ACCESS", str(why)[:300])
                acceptance_services = acceptance_services - set(unreachable)
                acceptance = (Acceptance(auth,db,settings,source_user,target_user,acceptance_services)
                              if acceptance_services else None)
                if acceptance is not None:
                    result["acceptanceRunId"] = acceptance.run_id
                    if not acceptance.ready():
                        raise RuntimeError("Source manifest could not be completed: "+json.dumps(acceptance.errors))
        # One service failing must not take the others with it. A user whose
        # Drive is switched off used to lose their mail as well: Drive
        # raised, the single try block around every service caught it, and
        # gmail, calendar, contacts and tasks were never reached. The user
        # came back FAILED having migrated nothing, though five of the six
        # services were available to them. Migrate what the account has.
        for name, wanted, run_service in plan:
            if not wanted or SHUTDOWN.is_set() or name.removesuffix("_settings") in no_access:
                continue
            try:
                with progress.at_work(source_user):
                    result["services"][name] = run_service()
                if isinstance(result["services"][name], dict) and result["services"][name].get("completion_incomplete"):
                    failures[name] = "Full source/destination ID coverage is incomplete; findings scheduled for repair"
                    # On the record per service, so a later pass cannot promote the user past it
                    # (_standing_failures); a clean re-run of this service clears it below.
                    db.log_audit(source_user, source_user, name, "FAILED", failures[name])
            except QuotaExhausted as exc:
                # Still the whole user's problem, not this service's. The cap
                # is a daily byte budget for the TARGET account, so it is
                # already spent for everything that follows, and the run is
                # meant to resume tomorrow rather than grind through five
                # more services against a budget of zero.
                log.warning("[%s] %s", source_user, exc)
                result["services"][name] = {"status": "PAUSED_QUOTA",
                                            "detail": str(exc)}
                if track_status:
                    db.set_identity_status(source_user, "PAUSED_QUOTA", str(exc))
                result["status"] = "PAUSED_QUOTA"
                result["elapsed_sec"] = round(time.time() - started, 1)
                return result
            except Exception as exc:      # noqa: BLE001 - next service still runs
                detail = explain_user_failure(exc, source_user, target_user,
                                              settings)
                if is_blocked_externally(exc):
                    # No licence, no mailbox: the account genuinely does not
                    # have this service. Not an error, and not something a
                    # re-run fixes -- recorded, skipped, and deliberately
                    # never added to services_done, so the moment a licence
                    # is assigned the next run picks this service back up.
                    if lacks(name.removesuffix("_settings")):
                        continue
                    unlicensed = people_left.no_licence(db, settings, source_user, target_user) if track_status else ""
                    no_access[name] = detail = "\n".join(filter(None, (unlicensed, detail)))
                    db.log_audit(source_user, source_user, name,
                                 "SKIPPED_NO_ACCESS", detail)
                    if unlicensed:      # nobody can use such an account: the rest comes with its licence (lesson 313)
                        break
                    log.warning("[%s] no %s on this account — skipping it and "
                                "continuing with the rest", source_user, name)
                elif SHUTDOWN.is_set():
                    # Stopped by the operator mid-service: the user ends INTERRUPTED (below) and
                    # the next run resumes it. Logged as a stop, not a failure with a traceback --
                    # one Stop printed 20 "gmail failed" tracebacks (account 3, 2026-11-03).
                    log.info("[%s] %s stopped by operator: %s", source_user, name, str(exc)[:160])
                    db.log_audit(source_user, source_user, name, "INTERRUPTED", detail)
                else:
                    failures[name] = detail
                    log.exception("[%s] %s failed", source_user, name)
                    db.log_audit(source_user, source_user, name, "FAILED", detail)

        if acceptance is not None:
            acceptance = acceptance.without(no_access)
        if acceptance is not None and not unlicensed:
            result["acceptance"] = acceptance.finish(repair=True,
                progress=lambda message: log.info("[%s] acceptance: %s", source_user,message))
            if not result["acceptance"]["complete"]:
                import known_issues
                why = known_issues.user_reason(db.conn, source_user)
                failures["acceptance"] = (f"open findings: {why}" if why else
                                          "Selected scope has unresolved validation, inventory or source-change findings")
            else:
                # Fresh same-job acceptance can resolve a deterministic initial copy failure.
                for service in list(failures):
                    if service in result["acceptance"]["services"]:
                        failures.pop(service,None)
                        stats=result["services"].get(service)
                        if isinstance(stats,dict):stats["completion_incomplete"]=False
        # A service that ran clean this time clears its own old FAILED row. Nothing did: a service
        # that failed once stayed "failed" in the ledger for ever (account 3, 2026-11-03: six mail rows
        # from a stopped run counted against the DMS hand-off after their mail had finished).
        if not SHUTDOWN.is_set():
            try:
                for name, stats in result["services"].items():
                    if name in failures or (isinstance(stats, dict) and stats.get("completion_incomplete")):
                        continue
                    prior = db.get_audit(source_user, source_user, name)
                    if prior and str(prior["status"]).startswith(("FAILED", "SKIPPED_NO_ACCESS", config.NO_SERVICE)):
                        db.log_audit(source_user, source_user, name, "SUCCESS", "cleared: a later run finished it")
            except Exception as exc:      # noqa: BLE001 - bookkeeping never fails a finished user
                log.debug("[%s] could not clear an old service failure: %s", source_user, exc)
        interrupted = SHUTDOWN.is_set() or (result.get("acceptance") or {}).get("state") == "INTERRUPTED"
        status = "INTERRUPTED" if interrupted else "DONE"
        if failures and not interrupted:
            status = "FAILED"
        elif any(isinstance(v, dict) and v.get("awaiting_dms") for v in result["services"].values()) and status == "DONE":
            status = "AWAITING_DMS"
        elif unlicensed or no_access and not result["services"] and set(no_access) - off_at_source:
            # Nothing this account has was in scope. BLOCKED, not FAILED:
            # waiting on a licence, not on a fix here.
            status = "BLOCKED"
        # A pass judges only the services it ran. Status is one value per user, so the last pass used to
        # win: account 3, 13 Nov 2026 -- two users FAILED and 34 AWAITING_DMS after the mail pass all read
        # DONE once calendar/contacts/tasks ran clean, with nothing fixed and the mail still owed.
        # A service this run can never move (Keep without an admin) cannot hold the user at FAILED forever.
        never = {"keep"} if getattr(settings, "source_auth", "admin") == "user" else set()
        standing = _standing_failures(db, source_user, set(result["services"]) | never) if track_status else {}
        unread = (unread - whole) & set(result["services"])
        if status == "DONE" and standing:
            status = "FAILED"
        elif status in ("DONE", "AWAITING_DMS") and unread:
            status = prior_status if prior_status != "RUNNING" else "INTERRUPTED"
        elif status == "DONE" and prior_status == "AWAITING_DMS" and "gmail" not in result["services"]:
            status = "AWAITING_DMS"
        note = "; ".join(
            [f"{n}: {'off for this person on the source' if n in off_at_source else 'no access'}"
             for n in sorted(no_access)]
            + ([f"{n}: only the last {delta_days} day(s) read -- a full run copies the rest" for n in sorted(unread)])
            + ([f"{n}: failed in an earlier pass -- {why[:160]}" for n, why in sorted(standing.items())]
               if status == "FAILED" and not failures else [])
            # the reason too: "drive: failed" alone sent people to logs that a repair
            # thread never wrote (live, ward1/12/15/16 on 2026-10-23)
            # A check cut short by a Stop or a memory pause did not FAIL: it did not
            # finish. Said so, or an interrupted user read like one with differences.
            + [f"{n}: interrupted -- re-run to finish" if interrupted and n == "acceptance"
               else f"{n}: failed -- {str(failures[n])[:160]}" for n in sorted(failures)])

        # A pass that ran nothing says nothing about whether this user is
        # finished. Promoting them anyway is how two users whose audit rows
        # still read "exhausted 6 retries on HTTP 401" came to be reported as
        # DONE by a delta that touched neither of them -- the headline went
        # from "2 users failed" to "0 users failed" on the strength of no work
        # at all. Leave the previous status standing and say so.
        #
        # Only when nothing was ATTEMPTED, though. A user whose every service
        # was refused has an answer, and restoring PENDING over it would
        # throw that answer away.
        if track_status and not (result["services"] or no_access or failures):
            # RUNNING is already on the row by this point, so put the prior
            # status back rather than stranding the user mid-flight.
            log.warning("[%s] every selected service was disabled; restoring "
                        "status %s rather than marking %s",
                        source_user, prior_status or "PENDING", status)
            db.set_identity_status(source_user, prior_status or "PENDING")
            result["status"] = "NOOP"
        elif track_status:
            db.set_identity_status(source_user, status, note)
            if status in ("DONE", "AWAITING_DMS"):
                # A `user` row is written only by a failure. One left FAILED/BLOCKED after the user later finished
                # kept counting in every report and opened watch_unclassified (a. -> b., 6 Dec 2026: 193 rows from
                # the 2 Dec network drop, and p071's one-off refused token) -- replace it; log_audit records the retry.
                prev = db.get_audit(source_user, source_user, "user")
                if prev and prev["status"] in ("FAILED", "BLOCKED"):
                    db.log_audit(source_user, source_user, "user", "SUCCESS", "finished on a later pass")
                # Only what actually ran. The skipped services stay absent,
                # which is what makes _already_done return False and bring
                # this user back once the licence is there.
                db.mark_services_done(source_user, _services_that_succeeded(
                    result["services"], lambda name: db.conn.execute(
                        f"SELECT 1 FROM id_mapping WHERE source_user=? AND type IN ({','.join('?' * len(_SERVICE_ITEMS.get(name, ())))}) LIMIT 1",
                        (source_user, *_SERVICE_ITEMS.get(name, ()))).fetchone() is not None))
            elif unread:
                done = set(_services_that_succeeded(result["services"])) - unread
                if done:
                    db.mark_services_done(source_user, done)
            result["status"] = status
        else:
            result["status"] = status
        if unlicensed:
            people_left.leave_out(db, settings, source_user, unlicensed)
        if no_access:
            result["no_access"] = no_access
        if failures:
            result["failed_services"] = failures

    except Exception as exc:  # noqa: BLE001 - worker must not propagate
        log.exception("[%s] user migration failed", source_user)
        detail = explain_user_failure(exc, source_user, target_user,
                                      settings)
        # BLOCKED, not FAILED, when the obstacle is outside this tool.
        #
        # An account with no Workspace licence has no Gmail at all. No
        # retry, scope, quota or code change reaches it -- confirmed against
        # the live tenants, where the Licensing API answers HTTP 412 "There
        # aren't enough available licenses" because both hold 201 accounts
        # against 200 seats. Reporting that beside genuine errors trains
        # people to skim a failure list that is supposed to demand
        # attention.
        #
        # Still not DONE, so it retries the moment a seat is freed --
        # _already_done skips only DONE, and this state is deliberately not
        # that. It is "waiting on you", not "finished" and not "broken".
        blocked = is_blocked_externally(exc)
        status = "BLOCKED" if blocked else "FAILED"
        if track_status:
            db.set_identity_status(source_user, status, detail)
        db.log_audit(source_user, source_user, "user", status, detail)
        result["status"] = status
        result["error"] = detail

    result["elapsed_sec"] = round(time.time() - started, 1)
    if (track_status and "gmail" in services and result.get("status") == "DONE"
            and not full_mail_check(settings) and not SHUTDOWN.is_set()):
        from mail_completion import compare_mail_counts
        # The final Delta after a domain switch (MAIL_GAP_FINAL): no import follows it, so whatever is missing is copied
        # here whatever its size; every other run only names it (lesson 81).
        final = os.getenv("MAIL_GAP_FINAL") == "1"
        result["mailCountCheck"] = compare_mail_counts(auth, db, settings,
            progress=lambda message: log.info("[%s] %s", source_user, message),
            source_users=(source_user,), repair_max=10**9 if final else 0)
    if checkpoints:
        from migration_checks import capture_and_save
        result["storage_check"] = capture_and_save(auth, db, source_user, target_user, services, "after")
    log.info("[%s] finished in %.1fs: %s", source_user,
             result["elapsed_sec"], json.dumps(result.get("services", {})))
    # A finished user is checked against both tenants straight away -- what THIS pass
    # finished, so an ordered run verifies Drive as soon as Drive is done and mail when
    # mail is. Never for a dry run or a sample (track_status is off for both: neither
    # finished anything), and never able to fail the migration.
    if track_status and result.get("status") == "DONE" and getattr(settings, "verify_on_complete", False) and acceptance is None:
        import verify_sample
        from resilience import retry_on_google_error
        done = [s for s in verify_sample.ALL_SERVICES
                if (s == "directory" and getattr(settings, "source_auth", "admin") != "user"
                    or s in _services_that_succeeded(result["services"]))
                and (s != "gmail" or full_mail_check(settings))]
        if done:
            VERIFY.submit(verify_sample.verify_user, auth, db, settings, source_user, tuple(done),
                          settings.verify_sample_per_service,
                          retry_on_google_error(max_retries=settings.max_retries))
    # Same trigger, same queue (both are checks that must never hold a migration worker;
    # see _VerifyQueue) -- an exhaustive count instead of a sample. Every service, not only
    # the ones this pass finished: an earlier pass may have finished others already, and a
    # tally re-run just recounts what is already correct.
    # ponytail: shares VERIFY's 2 threads with the (lighter) sampled check above; split
    # into its own pool if a heavy tally is seen to bottleneck verify's own results.
    if track_status and result.get("status") == "DONE" and getattr(settings, "tally_on_complete", False):
        import tally
        from resilience import retry_on_google_error
        VERIFY.submit(tally.tally_user_and_save, auth, db, settings, source_user, target_user,
                      retry_on_google_error(max_retries=settings.max_retries))
    return result


def _coordination_enabled() -> bool:
    """Is this run sharing a user list with other machines?

    Off unless a coordinator is configured, so every existing single-box
    install behaves exactly as before -- no claims table, no extra calls, no
    new way to fail. Turning it on is one environment variable.
    """
    return bool(user_claims.coordinator_url())


def _renew_until(stop: threading.Event, account_id, source_user: str) -> None:
    """Hold this node's lease for as long as the user is in flight.

    A user can take an hour; the lease is five minutes. Without this the
    claim would lapse mid-migration and the user would read as abandoned
    while it was actively being worked on.

    A renewal that returns False means the claim is no longer ours -- an
    operator forced it to another node -- and there is nothing useful this
    thread can do about it, so it stops renewing and lets the log say so.
    The migration itself is deliberately NOT interrupted: killing it in the
    middle would leave a half-migrated user, which is worse than finishing
    work whose ownership record has moved.
    """
    while not stop.wait(user_claims.RENEW_EVERY):
        try:
            if not user_claims.renew(account_id, source_user):
                log.warning("lease for %s is no longer held by this node; "
                            "another node may have been forced onto it",
                            source_user)
                return
        except Exception as exc:      # noqa: BLE001 - never kill the migration
            # A coordinator blip must not end a run that is otherwise fine.
            # The lease may lapse, which surfaces as a stale claim an
            # operator can see, rather than as a failed migration.
            log.warning("could not renew lease for %s: %s", source_user, exc)


# What proves a service ran for a user: SUCCESS rows of these item types.
# One definition for the skip check and for `backfill-services`.
def _standing_failures(db, source_user: str, ran: set) -> dict:
    """{service: reason} for services NOT in this pass whose own last result is a failure. Each service
    records its outcome under (user, user, service); a clean re-run of that service clears it."""
    names = {s for p in ORDERED_PASSES for s in p} - set(ran)
    if not names:
        return {}
    rows = db.conn.execute(
        "SELECT item_type, error_message FROM audit_log WHERE source_user=? AND item_id=? "
        "AND (status LIKE 'FAILED%' OR status=?)", (source_user, source_user, config.NO_SERVICE)).fetchall()
    # What the old account stopped giving out half way is not migrated; what it never had, or all of which is there, is no failure.
    fine = {s for (who, s), some in not_there(db.conn).items() if who == source_user and (not some or s in db.services_done(who))}
    return {r["item_type"]: (r["error_message"] or "failed") for r in rows if r["item_type"] in names - fine}


SERVICE_EVIDENCE = {
    "drive": ("file", "folder"),
    "gmail": ("message", "label", "draft"),
    "calendar": ("event", "calendar"),
    "chat": ("chat_space", "chat_message"),
    "contacts": ("contact", "other_contact", "contact_group"),
    "tasks": ("task",),
    "keep": ("keep_note",),
}


def _services_proven(db, source_email: str) -> set:
    have = db.summary(source_email) or {}
    done_types = {k.split(":", 1)[0] for k, v in have.items()
                  if k.endswith(":SUCCESS") and v["count"] > 0}
    return {s for s, types in SERVICE_EVIDENCE.items() if done_types & set(types)}


def _services_already_done(db, r, services) -> bool:
    """Skip this user for these services only if the ledger says they ran.

    A DONE user with no per-service record (a ledger older than
    services_done) used to be ASSUMED to have run whatever was asked, with a
    warning nobody read. Twice that skipped real work: five users of a
    Gmail/Calendar/Chat run, and later 22 users of a whole-tenant run whose
    mail, calendar, contacts, tasks and chat were never attempted -- Drive
    migrated, everything else zero rows, and the tally reading the same
    "Short" as users merely waiting on the DMS. Now the ledger's own evidence
    decides, the same rule backfill-services already used. Erring this way
    costs a re-walk (items are skipped by mapping), never a skipped user.
    """
    if r["status"] != "DONE":
        return False
    done = db.services_done(r["source_email"])
    if not done:
        done = _services_proven(db, r["source_email"])
        # A few successful messages prove a partial copy, not that pagination
        # reached the end. A stopped legacy mail run must be walked again.
        done.discard("gmail")
        missing = set(services) - done
        if missing:
            log.warning("%s is DONE with no per-service record; the ledger shows "
                        "no work for %s, so running it", r["source_email"],
                        ",".join(sorted(missing)))
    return set(services) <= done


def _pass_user_pairs(db, settings, services, delta, only):
    """Eligible users for one pass, before process sharding or profile writes."""
    rows = [r for r in db.all_identities() if r["entity_type"] == "user"]

    def _already_done(r) -> bool:
        """
        Has this user finished *the services being asked for*?

        `status` is per-user, not per-service. A phased run that completed
        Drive marked every user DONE, so the Gmail phase that followed skipped
        all of them -- migrating nothing, recording nothing, and reporting a
        98.8% shortfall it could not explain. Restarts still need to be cheap,
        so the check is now per-service rather than removed.
        """
        return _services_already_done(db, r, services)

    # A redo run (REDO_UNREWRITTEN_LINKS) exists to revisit what was already copied --
    # mail, events, and native Drive files (repointed in place) -- so none of those
    # passes may skip the users who have them. Live, the Drive pass of a redo said "no
    # users to process" and repointed nothing.
    redo = (getattr(settings, "redo_unrewritten_links", False)
            and getattr(settings, "rewrite_drive_links", False)
            and bool(set(services) & {"gmail", "calendar", "drive"}))
    pairs = [
        (r["source_email"], r["target_email"])
        for r in rows
        if delta or redo or not _already_done(r)
    ]

    if only:
        wanted = {u.lower() for u in only}
        pairs = [p for p in pairs if p[0] in wanted]

    return pairs


def shard_of(user: str, n: int) -> int:
    """Which of n processes holds this user: by a stable hash of the address, never by position. Each process builds
    its own list and drops users the ledger shows done at its own moment, while the others write that ledger; a slice
    by position (pairs[k::n]) then shifted, and one user ran in two processes at once -- t02's mail inserted twice,
    18 duplicates (fp2-live F-kill, 24 Nov 2026)."""
    import zlib
    return zlib.crc32(user.strip().lower().encode()) % max(1, n)


def run_batch(auth: AuthManager, db: MigrationDB, settings: Settings,
              services: set[str], delta: bool, delta_days: int,
              only: list[str] | None = None) -> list[dict]:
    """Fan out across users with a bounded thread pool."""
    import scope_filter      # a date window chosen for this account (MIGRATE_SINCE/UNTIL) is saved for every reader
    conn = getattr(db, "conn", None)      # a stand-in ledger has none: no window
    window = (scope_filter.save_from_env(conn) or scope_filter.load(conn)) if conn is not None else None
    if window and scope_filter.describe(window):
        log.info("scope: %s", scope_filter.describe(window))
    pairs = _pass_user_pairs(db, settings, services, delta, only)
    # One process of a pass split across several (_run_pass_in_processes): a
    # disjoint, stable slice of the users, so no two processes ever hold one.
    shard = os.getenv("MIGRATE_SHARD")
    if shard:
        k, n = (int(x) for x in shard.split("/"))
        pairs = [p for p in pairs if shard_of(p[0], n) == k]

    if not pairs:
        log.warning("no users to process — check identity_map")
        return []

    # Profiles are reported, never a reason to hold a user's data back (the operator's
    # rule, 2026-10-23): a Directory outage blocked every user of a run, and one name
    # Google would not take (admin@mdharan) would have blocked that user for good.
    # A failure is a profile finding (User profiles panel, the One-to-one directory
    # row); a user whose account could not be made fails when its data cannot land.
    # Not in a catch-up: its one look, before the passes, is enough (_ensure_run_accounts). Every pass of every
    # process read both Workspaces' whole directories again, for nothing: these accounts are long there.
    try:
        profile_failed = set() if delta else _ensure_target_accounts(auth, settings, pairs, db=db) or set()
    except Exception as exc:
        log.error("could not read/sync source-backed profiles (users still migrate): %s", exc)
        profile_failed = set()
    for source in sorted(profile_failed):
        log.warning("[%s] Directory profile not reconciled; migrating the data anyway -- "
                    "see User profiles", source)

    # Only in a pass that copies Drive: reopening forgets Drive mappings, and in a later pass of an
    # ordered run (mail) nothing re-copies them -- live (account 3, 2026-11-03 03:28) a stale-ledger
    # repair at the start of the mail pass forgot it.department@'s 2,053 mappings after Drive had run,
    # and the mail scan then blocked on links to its own files. A mail-only pass leaves it to the
    # next run's Drive pass (and its link scan blocks meanwhile, which is the safe side).
    if "drive" in services:
        _warn_if_ledger_is_stale(db, auth, pairs)
        _reopen_lost_mappings(db, [p[0] for p in pairs])

    # Worker count used to be decided ONCE, when Settings() was built at
    # process startup, and frozen for the rest of the process -- including
    # every later pass of an --ordered run (drive, then mail, then the
    # rest), each of which calls run_batch fresh. A pass that started while
    # the memory watchdog's own probe read low usable RAM stayed stuck at
    # that size even after a later pass had room to grow into, and a mail
    # pass paid whatever pool size drive's heavier download_upload budget
    # needed. This does not resize a pool already dispatching --
    # ThreadPoolExecutor only spawns threads at submit() time, and every
    # pair for a pass is submitted in one batch below, so a mid-pass resize
    # would be a no-op. Re-probing here, once per pass, is real and costs
    # nothing new: it is the same resources.recommend() Settings() already
    # calls, just called again at the one place a fresh pool IS built.
    #
    # An operator who pinned USER_WORKERS (env or --workers, which mirrors
    # into the same env var) has decided; re-probing would silently
    # override that choice on the very next pass.
    if not os.getenv("USER_WORKERS"):
        fresh = config._auto("user_workers", settings.user_workers)
        if fresh != settings.user_workers:
            log.info("worker count re-sized %d -> %d for this pass (services=%s)",
                     settings.user_workers, fresh, ",".join(sorted(services)))
            settings.user_workers = fresh

    log.info("dispatching %d users across %d workers (services=%s, delta=%s)",
             len(pairs), settings.user_workers, ",".join(sorted(services)), delta)
    automatic_repairs = (not settings.dry_run and getattr(settings, "sample_limit", None) is None
                         and getattr(settings, "auto_repair_on_verification", False)
                         and not inline_acceptance_enabled(settings,delta=delta))
    if automatic_repairs:
        import verification_repairs
        verification_repairs.enable(db)
    if not settings.dry_run and getattr(settings, "sample_limit", None) is None:
        # What a real run migrated is a fact, whatever the repair policy: recorded only beside automatic repairs, a
        # contacts run with inline acceptance never entered the scope, and its finding read OUT_OF_SCOPE
        # (err:contacts.unmapped_source, VM, 28 Nov 2026).
        import verification_repairs
        try:
            verification_repairs.allow_services(db, services)
        except Exception as exc:      # noqa: BLE001 - the scope is advice for repairs; it never stops a run
            log.warning("could not record this run's services in the repair scope: %s", exc)

    results: list[dict] = []
    coordinated = _coordination_enabled()
    account_id = getattr(settings, "account_id", None)
    svc_label = ",".join(sorted(services))

    def _one(src: str, tgt: str) -> dict | None:
        """Migrate one user, holding its claim for the whole time.

        Returns None when another node owns the user -- as_completed then
        simply has nothing to add, which is the correct outcome: this node
        did not do that work and must not report on it.
        """
        if not coordinated:
            import metrics
            metrics.METRICS.worker_started(settings.user_workers)
            try:
                return migrate_user(auth, db, settings, src, tgt,
                                    services, delta, delta_days)
            finally:
                # The user boundary is the only place RSS distinguishes a
                # leak from ordinary concurrency cost: per-user state should
                # be gone by now, so anything still held is held wrongly.
                memtrace.user_finished(src)
                metrics.METRICS.worker_finished()

        claimed, why = user_claims.acquire(account_id, src, services=svc_label)
        if not claimed:
            log.info("skipping %s: %s", src, why)
            return None

        import metrics
        metrics.METRICS.worker_started(settings.user_workers)
        stop = threading.Event()
        renewer = threading.Thread(
            target=_renew_until, args=(stop, account_id, src),
            name=f"lease-{src[:12]}", daemon=True)
        renewer.start()
        try:
            out = migrate_user(auth, db, settings, src, tgt,
                               services, delta, delta_days)
            # migrate_user never raises: its status says whether the user is finished. Claimed DONE, a failed or
            # stopped one was "already migrated" to every later run (lesson 164).
            ended = str((out or {}).get("status") or "")
            user_claims.finish(account_id, src, detail=ended,
                               status="DONE" if ended in ("DONE", "AWAITING_DMS", "NOOP") else "FAILED")
            memtrace.user_finished(src)
            return out
        except BaseException as exc:
            # Record the failure against the claim before re-raising, so the
            # user shows as FAILED rather than sitting CLAIMED until the
            # lease lapses and looking like a live node still working on it.
            user_claims.finish(account_id, src, status="FAILED",
                               detail=str(exc)[:400])
            raise
        finally:
            stop.set()
            renewer.join(timeout=2)
            metrics.METRICS.worker_finished()

    with futures.ThreadPoolExecutor(
        max_workers=settings.user_workers, thread_name_prefix="user"
    ) as pool:
        pending = {pool.submit(_one, s, t): s for s, t in pairs}
        for fut in futures.as_completed(pending):
            try:
                out = fut.result()
                if out is not None:
                    results.append(out)
            except Exception as exc:  # noqa: BLE001
                log.exception("worker for %s crashed: %s", pending[fut], exc)
    if automatic_repairs and SHUTDOWN.is_set():
        verification_repairs.pause(db)
    return results


# ======================================================================
# Memory watchdog
#
# Convert catastrophic memory pressure into a clean, resumable pause. The
# executor, submit-all submission, worker lifecycle and ledger are all
# untouched: the watchdog just flips SHUTDOWN once sustained severe pressure is
# confirmed, workers finish their CURRENT service (they already check SHUTDOWN
# between services), and the run exits PAUSED to resume from the ledger.
#
# There is deliberately no admission gate. Queued tasks are ~2.2 KB each (heavy
# per-user state is built inside migrate_user, not at submit time), so the
# active working set is bounded by ThreadPoolExecutor(max_workers=N) either
# way; an admission gate would protect memory that was never in use.
# ======================================================================
def _memory_watchdog(stop_event: threading.Event, shutdown=SHUTDOWN,
                     pause_event=MEMORY_PAUSE, probe_fn=None,
                     poll: float = WATCHDOG_POLL_SEC,
                     samples: int = WATCHDOG_SUSTAINED_SAMPLES,
                     reminder: float = MEMORY_REMINDER_SEC) -> None:
    """
    Daemon thread that runs for the whole migration.

    Before a drain it polls a cached probe and counts consecutive severe
    samples; after `samples` of them it logs the transition and flips SHUTDOWN
    exactly once. It then stops probing and only emits a periodic reminder
    while in-flight services finish. Exits when the main thread sets
    `stop_event` (run_batch returned) or the process dies (daemon).

    Must never raise and never busy-loop: every path through the loop sleeps at
    least `poll` seconds via stop_event.wait(), and a failing probe is logged
    and skipped rather than propagated.
    """
    probe_fn = probe_fn or cached_probe
    consecutive = 0
    last_reminder = 0.0
    while not stop_event.wait(poll):
        if shutdown.is_set():
            # Draining: workers are still finishing their current service.
            if pause_event.is_set() and time.monotonic() - last_reminder >= reminder:
                log.warning("Still waiting for current services to finish — "
                            "the migration will pause. Re-run to resume.")
                last_reminder = time.monotonic()
            continue
        try:
            snapshot = probe_fn()
        except Exception as exc:  # noqa: BLE001 - a broken probe must not kill the run
            log.warning("Memory probe failed: %s — retrying", exc)
            consecutive = 0
            continue
        if pressure_severe(snapshot):
            consecutive += 1
            if consecutive == 1:
                log.warning("Memory pressure detected — confirming before pausing.")
            elif consecutive >= samples:
                log.warning("Entering drain mode — waiting for current services "
                            "to finish.")
                pause_event.set()
                shutdown.set()
                last_reminder = time.monotonic()
        else:
            if consecutive:
                log.warning("Memory pressure subsided.")
                consecutive = 0


def _gate_on_delegation(settings: Settings) -> None:
    """Stop before the batch if a tenant cannot mint the token it will need.

    Every per-user failure this prevents used to arrive eight minutes into a
    run as a raw `unauthorized_client` naming neither the tenant nor the
    scope, and left a FAILED ledger row against a user nothing was wrong
    with. One combined token mint per tenant answers it up front; only a
    failure pays for the per-scope walk that produces the diagnosis.

    Skippable via MIGRATE_SKIP_SCOPE_CHECK=1 -- an offline rehearsal against
    a fixture ledger has no tenant to probe, and this must never be the
    reason such a run cannot start.
    """
    if os.getenv("MIGRATE_SKIP_SCOPE_CHECK", "").strip() in ("1", "true", "yes"):
        log.info("scope preflight skipped (MIGRATE_SKIP_SCOPE_CHECK)")
        return
    try:
        import scope_guard
    except Exception as exc:      # noqa: BLE001 - never block on the guard
        log.warning("scope preflight unavailable: %s", exc)
        return
    try:
        try:
            repaired = scope_guard.ensure(settings)
        except scope_guard.ScopeGapError:
            # Every optional pass is on by default. One the tenant has not granted
            # (and the unattended re-grant above could not fix) is switched off by
            # name instead of stopping the run -- and handed down to any process
            # this run starts. Only a gap in what every run needs still stops it.
            import fidelity
            notes = fidelity.drop_ungranted(settings, fidelity.probe_for(settings),
                                            export_env=True)
            for note in notes:
                log.warning("%s", note)
                print(f"NOTE {note}", flush=True)
            if not notes:
                raise
            repaired = scope_guard.ensure(settings, auto_repair=False)
    except scope_guard.ScopeGapError as gap:
        # Deliberately not a traceback: this is an operator-facing
        # instruction, and the stack tells them nothing they can act on.
        sys.exit("\nNot started — nothing has been migrated.\n"
                 f"{scope_guard.describe(gap.gaps)}\n\n"
                 "Run this again once that is put right. "
                 "Set MIGRATE_SKIP_SCOPE_CHECK=1 to bypass this check.")
    except Exception as exc:      # noqa: BLE001 - advisory, never blocking
        # A probe that itself fails (network, clock skew) must not stop a
        # migration that would otherwise work. The run will surface any real
        # scope problem the old way.
        log.warning("scope preflight could not complete: %s", exc)
        return
    for gap in repaired:
        log.warning("scope preflight repaired %s: granted %s",
                    gap.tenant, ", ".join(gap.missing))
    # The source key must hold exactly the migration's scopes. Only acted on once
    # the seeder has its own key -- narrowing first would cut off a seed.
    try:
        import separate_credentials
        did = separate_credentials.narrow_if_wide(settings)
        if did:
            log.warning("scope preflight: %s", did)
            print(f"NOTE {did}", flush=True)
    except Exception as exc:      # noqa: BLE001 - advisory, never blocking
        log.warning("source scope narrowing check could not run: %s", exc)


def _customer_source_reads_only(settings) -> None:
    """A customer's source (not a declared sandbox) is copied, never changed: the two modes
    that write it outside auth.ReadOnlyDrive -- move (takes files out) and link_flip (makes
    them public) -- are refused. Server-side copy, the default, stays."""
    import verify_scopes
    if not verify_scopes.customer_source(settings):
        return
    if settings.transfer_mode in ("move", "link_flip"):
        print(f"{settings.transfer_mode.upper()} REFUSED: {settings.source_domain} is a customer "
              f"tenant; it is only read. Use server_side (default) or download_upload.", flush=True)
        raise SystemExit(2)


def _gate_on_move(auth, settings) -> None:
    """A move run first proves the source lets files leave (drive_engine.move_preflight):
    refused, nothing has moved and the run stops saying what to change."""
    if getattr(settings, "transfer_mode", None) != "move" or getattr(settings, "dry_run", False):
        return
    import drive_engine
    why = drive_engine.move_preflight(auth, settings)
    if why:
        print(f"MOVE REFUSED: {why}", flush=True)
        raise SystemExit(2)
    print("MOVE CHECK: the source lets files move to the target", flush=True)


# A refusal for the whole tenant, not one user: the key's own access is refused.
_SOURCE_DOWN = ("HttpError 401", "returned 401")


def _gate_on_source(auth, settings) -> None:
    """Before anything is written, one read of the source admin's Drive. A refusal stops the run here; any other error is
    only logged -- a blip must never cost a run its start. That this account has no Drive (any more) is neither: it is
    recorded for each person whose it is, and the rest goes on (lesson 316). It refused every run until then, also while
    Google still gave out everybody's email (lesson 325)."""
    admin = getattr(settings, "source_admin", "")
    if getattr(settings, "dry_run", False) or not admin:
        return
    try:
        auth.api("source", "drive", admin).about().get(fields="user(emailAddress)").execute()
    except Exception as exc:      # noqa: BLE001 - classified below
        text = f"{type(exc).__name__} {exc}"
        if no_service(exc):
            print(f"SOURCE CHECK: {admin} has no Drive in the old Workspace; each person is asked for their own", flush=True)
            return
        if not any(s in text for s in _SOURCE_DOWN):
            log.warning("source check could not be made (%s); running anyway", text[:200])
            return
        print(f"SOURCE REFUSED: the source tenant's Drive refuses its own admin ({admin}): "
              f"{text[:300]}. This is the whole tenant, not one user -- check the source Admin "
              f"console (Billing > Subscriptions; Apps > Google Workspace > Drive and Docs is "
              f"on). Nothing was migrated.", flush=True)
        raise SystemExit(2)
    print("SOURCE CHECK: the source admin's Drive answers", flush=True)


def _say_source_access(settings) -> None:
    """One line in every run's log: can this run write to the source? After the gate,
    so a pass it switched off is not counted -- the record a real client's run needs."""
    from config import source_scopes
    try:
        writes = sorted(s.rsplit("/", 1)[-1] for s in source_scopes(settings)
                        if not s.endswith(".readonly"))
    except Exception as exc:      # noqa: BLE001 - a log line must never stop a run
        log.warning("could not say what this run can do to the source: %s", exc)
        return
    print("SOURCE ACCESS: read-only" if not writes
          else f"SOURCE ACCESS: can write ({', '.join(writes)})", flush=True)
    if settings.transfer_mode == "move":
        print("SOURCE ACCESS: this run MOVES Drive files out of the source; they leave it",
              flush=True)


def demote_stale_running(db, only=None) -> int:
    """Mark users left RUNNING by a run that is no longer alive.

    job_admission allows one job per tenant, so at the moment a run starts
    nothing else is touching this ledger -- any user still marked RUNNING
    was abandoned by a previous process, not being worked on now.

    That state does outlive its process. A delta deadlocked and had to be
    killed; nineteen users caught the shutdown and became INTERRUPTED,
    three did not and stayed RUNNING with nothing behind them. The page
    then reported three users migrating indefinitely.

    INTERRUPTED rather than PENDING: the work that did land is real, and
    _already_done treats INTERRUPTED as unfinished, so the next run picks
    them up without discarding what they achieved.
    """
    selected = tuple(user.lower() for user in only) if only else ()
    where = "WHERE status='RUNNING'"
    if selected:
        where += f" AND lower(source_email) IN ({','.join('?' for _ in selected)})"
    cur = db.conn.execute(
        "UPDATE identity_map SET status='INTERRUPTED', "
        "notes='left RUNNING by a run that is no longer alive' "
        + where, selected)
    db.conn.commit()
    return cur.rowcount


def _phase_name(one) -> str:
    return "+".join(sorted(one))


def _open_run_record(db, settings, plan, recordable: bool):
    """The run's phase record (run_phases.py): its passes, 'after_drive' behind Drive, and the
    follow-ons the API asked for in RUN_FOLLOW_ONS. A sample, a chosen few, a delta or a dry run
    keeps none by default. The recovery campaign can explicitly record its selected twin so a
    rebooted retry resumes from this run's saved phase; ordinary selected-user launches still
    keep no account-wide record.
    Returns the record's id, or None (a record is a report: it never stops a run)."""
    if not recordable or getattr(settings, "dry_run", False):
        return None
    names = []
    for one in plan:
        names.append(_phase_name(one))
        if "drive" in one:
            names.append("after_drive")
    try:
        asked = os.getenv("RUN_FOLLOW_ONS")
        follow = None if asked is None else [f for f in asked.split(",") if f]
        return run_phases.begin(db, names, follow, os.getpid())
    except Exception as exc:      # noqa: BLE001
        log.warning("could not open the run's phase record: %s", exc)
        return None


def _phase_skippable(db, rec, name, settings, services, delta, only) -> bool:
    """A pass the record calls DONE is skipped only if the ledger agrees: no user still needs
    these services (one FAILED, interrupted or never-reached user brings the pass back)."""
    if rec is None or not run_phases.is_done(db, rec, name):
        return False
    try:
        return not _pass_user_pairs(db, settings, services, delta, only)
    except Exception:      # noqa: BLE001 - cannot tell: run it
        return False


def _phase_run(db, rec, name, fn):
    """fn() as one recorded phase: RUNNING, then DONE if it finished cleanly (not stopped or
    paused, no FAILED user), else STOPPED or FAILED -- also when it raised."""
    if rec is None:
        return fn()
    run_phases.set_state(db, rec, name, run_phases.RUNNING)
    try:
        out = fn()
    except (SystemExit, KeyboardInterrupt):
        run_phases.set_state(db, rec, name, run_phases.STOPPED)
        raise
    except BaseException as exc:
        run_phases.set_state(db, rec, name, run_phases.FAILED, f"{type(exc).__name__}: {exc}"[:300])
        raise
    out = out if isinstance(out, list) else []
    if SHUTDOWN.is_set() or MEMORY_PAUSE.is_set():
        run_phases.set_state(db, rec, name, run_phases.STOPPED)
    elif any(r.get("status") == "FAILED" for r in out):
        run_phases.set_state(db, rec, name, run_phases.FAILED, "some users failed")
    else:
        run_phases.set_state(db, rec, name, run_phases.DONE)
    return out


def _after_drive(db, auth, settings, only, more_passes: bool, delta: bool = False) -> None:
    """What follows a Drive pass, once its worker pool has drained."""
    # Shared drives are tenant-level, so only a whole-tenant run owns them --
    # and right after Drive, before mail, for the same reason the passes are
    # ordered at all: a link in mail can name a shared-drive file too.
    if not only and not getattr(settings, "sample_limit", None):
        _migrate_shared_drives(db, auth, settings, delta)
    # The next pass uses these Drive mappings to rewrite links. This repair
    # scans the entire account, so only a whole-tenant run can request it.
    if more_passes and not only:
        _repair_between_passes(db, auth, settings)
    # Every folder this pass brought is there now, so what people keep in each other's can go in: after every Drive pass,
    # a catch-up's and one for named people too, and with repairs switched off -- it is part of the migration (lesson 254).
    try:
        import repair
        if settings.dry_run:
            return
        pl = repair.place_unreached(auth, db, settings, apply=True)
        if pl["moved"] or pl["shortcut"] or pl["errors"]:
            log.info("placed %d item(s) in colleagues' folders, %d by shortcut, %d error(s): %s",
                     pl["moved"], pl["shortcut"], len(pl["errors"]), "; ".join(pl["errors"][:3]))
    except Exception as exc:      # noqa: BLE001 - what is migrated stays; the next pass tries again
        log.warning("items not placed in colleagues' folders: %s", str(exc)[:200])
    try:
        import repair
        mk = repair.carry_marks(auth, db, settings, only)
        if mk["carried"] or mk["errors"]:
            log.info("put %d star(s) and folder colour(s) on colleagues' items and in shared drives, %d error(s): %s",
                     mk["carried"], len(mk["errors"]), "; ".join(mk["errors"][:3]))
    except Exception as exc:      # noqa: BLE001
        log.warning("stars and folder colours on colleagues' items not carried: %s", str(exc)[:200])
    if not more_passes:      # files alone were asked for
        return
    # An email of before whose file came only now: its owner signed in later, or Google refused it until today (lesson 317).
    try:
        import repair
        rl = repair.relink_pending_mail(auth, db, settings, apply=True)
        if rl["relinked"] or rl["errors"]:
            log.info("replaced %d email(s) with links to files that came since, %d error(s): %s",
                     rl["relinked"], len(rl["errors"]), "; ".join(rl["errors"][:3]))
    except Exception as exc:      # noqa: BLE001
        log.warning("emails with links to files that came since not corrected: %s", str(exc)[:200])


def _run_with_memory_pause(auth, db, settings, services, delta, delta_days,
                           only=None, passes=None, after=None) -> list[dict]:
    """run_batch under the memory watchdog; exits PAUSED if it fires.

    Registration lives HERE rather than at the call sites, because putting
    it at one of them is what went wrong: cmd_migrate wrapped itself in
    _registered and cmd_delta did not, so every delta run was invisible to
    the admission ledger. All three consequences in _registered's docstring
    were live for deltas -- the dashboard drew a running tenant as idle,
    MAX_CONCURRENT_TENANT_JOBS could not see the run so a second one could
    start on top of it, and the worker pool sized itself as though it owned
    the machine alone. Every path into run_batch goes through this function,
    so no future command can forget.
    """
    _customer_source_reads_only(settings)
    _gate_on_delegation(settings)
    _gate_on_move(auth, settings)
    _gate_on_source(auth, settings)
    import readiness
    readiness.gate(settings)
    _say_source_access(settings)
    try:
        stale = demote_stale_running(db, only=only)
        if stale:
            log.warning("%d user(s) were still marked RUNNING by a previous "
                        "run that is no longer alive; re-opening them", stale)
    except Exception as exc:      # noqa: BLE001 - advisory, never blocking
        log.warning("could not demote stale RUNNING users: %s", exc)
    try:
        reopened = reconcile_service_markers(db, only=only)
        for user, svc in reopened[:20]:
            log.warning("re-opening %s for %s: marked done but migrated "
                        "nothing and recorded failures", svc, user)
        if len(reopened) > 20:
            log.warning("... and %d more re-opened", len(reopened) - 20)
    except Exception as exc:      # noqa: BLE001 - advisory, never blocking
        log.warning("could not reconcile service markers: %s", exc)
    memtrace.start()
    MEMORY_PAUSE.clear()
    stop = threading.Event()
    watchdog = threading.Thread(target=_memory_watchdog, args=(stop,),
                                name="watchdog", daemon=True)
    watchdog.start()
    flusher = threading.Thread(
        target=_metrics_flusher, args=(stop, db),
        kwargs={"run": _run_label(settings, "delta" if delta else "migrate")},
        name="metrics", daemon=True)
    flusher.start()
    threading.Thread(target=_heartbeat, args=(stop,), name="heartbeat", daemon=True).start()
    try:
        # BITPORT_JOB_NAME: a benchmark arm (ab_transfer) is not a migration of the account, and
        # judged as one it opened "users_failed" incidents for its test users (#2, #6, #7).
        with _registered(os.getenv("BITPORT_JOB_NAME") or ("delta" if delta else "migrate"),
                         getattr(settings, "account_id", None)):
            # `passes` is an --ordered run: the same services, as separate passes
            # across ALL users. They live inside this ONE registration, memory
            # watchdog and Stop handler: a pass registering and releasing on its
            # own would drop the run out of the admission table between passes,
            # and everything that watches that table -- the slot cap, the
            # dashboard, the run watcher -- would see a run that had finished.
            results = []
            plan = passes or [services]
            everything = set().union(*plan)
            whole_tenant = not only and not getattr(settings, "sample_limit", None)
            # Before groups (their members) and before any pass: a share or a link
            # can only land on an account that exists, and a pass that created only
            # its own users left everyone after it for the next pass.
            # And before those: whose account is gone is left out, whose is back is gone on with (lesson 226).
            import people_left
            away, only = people_left.look(auth, db, settings, only, everything, delta)
            delta_days = max(delta_days, away)
            _ensure_run_accounts(auth, db, settings, only, everything, delta)
            # Adminless: every run is "everyone who signed in", and Groups is its only pre-pass step (the rest are
            # off without an admin), so a run naming its people still moves their groups.
            if (whole_tenant or getattr(settings, "source_auth", "admin") == "user") and not delta:
                _before_passes(db, auth, settings, everything)
            elif whole_tenant and _groups_due(db):
                _before_passes(db, auth, settings, everything, catch_up=True)
            os.environ["DRIVE_FAILED_USERS"] = ""
            # Split mode: the link-email inventory runs BESIDE the Drive pass, not after it. Its reads
            # are mail only, so they do not share the Drive pass's quota or the box's line; by the time
            # mail is delivered, the link list is already in the ledger (11 Nov 2026: a scan after Drive
            # added hours to the run).
            if ("drive" in everything and "gmail" in everything and getattr(settings, "mail_only_with_links", False)
                    and not settings.dry_run and not getattr(settings, "sample_limit", None)):
                _start_link_inventory(auth, db, settings, only)
            scoped_record = os.getenv("RUN_RECORD_SCOPED", "").strip().lower() in {"1", "true", "yes"}
            rec = _open_run_record(db, settings, plan,
                                   (whole_tenant or (scoped_record and not getattr(settings, "sample_limit", None)))
                                   and not delta)
            for i, one in enumerate(plan, 1):
                pn = _phase_name(one)
                if len(plan) > 1:
                    # Read back by the API to say which pass a live run is on. Carries
                    # the pid because the log is appended across runs, and a marker
                    # from the PREVIOUS run would otherwise read as this one's.
                    print(f"PASS {i}/{len(plan)} pid={os.getpid()}: {','.join(sorted(one))}",
                          flush=True)
                skipped = _phase_skippable(db, rec, pn, settings, one, delta, only)
                if skipped:
                    print(f"PASS {i}/{len(plan)} already done: {','.join(sorted(one))}", flush=True)
                    pass_results = []
                else:
                    pass_results = _phase_run(
                        db, rec, pn, lambda: _run_pass(auth, db, settings, one, delta, delta_days, only))
                failpoints.hit("run.pass_done")
                results += pass_results
                people_left.say_what_is_not_there(db, settings)      # of everybody at once: one person alone is another story
                if "drive" in one and i < len(plan):
                    # Read by migrate_user, in this process and in every shard of the
                    # next pass: a user whose Drive did not migrate keeps their mail
                    # and calendar back rather than having links left on the source.
                    held = _users_whose_drive_failed(pass_results)
                    os.environ["DRIVE_FAILED_USERS"] = ",".join(held)
                    if held:
                        log.warning("holding mail and calendar for %d user(s) whose Drive did not "
                                    "migrate in this run: %s", len(held), ", ".join(held[:10]))
                # A pause or a Stop ends the RUN, not just the pass: starting the
                # next one under sustained memory pressure, or after the operator
                # asked it to stop, is the opposite of what either means.
                if MEMORY_PAUSE.is_set() or SHUTDOWN.is_set():
                    break
                # The pass's failures by class (pass_retry.py): transient and quota ones retried here, the
                # unexplained user held (and an incident), the run goes on. Never raises.
                import pass_retry
                pass_retry.end_of_pass(db, auth, settings, one, pass_results, migrate_user,
                                       stop=lambda: SHUTDOWN.is_set() or MEMORY_PAUSE.is_set())
                # Shared drives are tenant-level, so only a whole-tenant run owns them --
                # and right after Drive, before mail, for the same reason the passes are
                # ordered at all: a link in mail can name a shared-drive file too.
                if "drive" in one and not (skipped and run_phases.is_done(db, rec, "after_drive")):
                    _phase_run(db, rec, "after_drive",
                               lambda: _after_drive(db, auth, settings, only, i < len(plan), delta))
            if "calendar" in everything and not settings.dry_run and not getattr(
                    settings, "sample_limit", None) and not (
                    MEMORY_PAUSE.is_set() or SHUTDOWN.is_set()):
                _sync_calendar_subscriptions(db, auth, settings, only)
            # The users verified as they finished are part of the run too: it is not over
            # until they are, or the job would read as finished while checks were running.
            left = VERIFY.drain(lambda: SHUTDOWN.is_set() or MEMORY_PAUSE.is_set())
            if left:
                log.warning("stopped with %d user verification(s) unfinished; re-run "
                            "verify_sample.py for those users", left)
            # `after` (cmd_migrate --verify-after) runs INSIDE the registration: the
            # run is still the run while it checks its own work, and leaving the
            # admission table first would show it finished, hand its slot to
            # another job and prompt the watcher to report on a run mid-flight.
            # Not after a Stop or a pause: an incomplete run has nothing to verify.
            if after is not None and not (MEMORY_PAUSE.is_set() or SHUTDOWN.is_set()):
                try:
                    after(results)
                except Exception as exc:      # noqa: BLE001 - a failed check must not undo the copy
                    log.exception("the post-run check failed")
                    print(f"VERIFY FAILED: {type(exc).__name__}: {exc}", flush=True)
    finally:
        stop.set()
        watchdog.join(timeout=WATCHDOG_POLL_SEC * 2 + 1)
    if MEMORY_PAUSE.is_set():
        log.warning("Migration paused — current services completed "
                    "successfully; re-run to resume.")
        print("\nMigration paused due to sustained memory pressure.")
        print("Current services completed successfully.")
        print("Re-run the same command to resume.")
        print("Progress is preserved in the migration ledger.")
        raise SystemExit(EXIT_PAUSED)
    return results


# ======================================================================
# Commands
# ======================================================================
def read_identity_csv_domains(path: str) -> list[dict]:
    """The source/target addresses in a CSV, without loading it."""
    import csv

    out = []
    try:
        with open(path, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                out.append({"source_email": (row.get("source_email") or "").strip(),
                            "target_email": (row.get("target_email") or "").strip()})
    except (OSError, csv.Error):
        return []
    return out


def cmd_init_db(args, settings: Settings, db: MigrationDB, auth: AuthManager):
    if args.identities:
        # Check before loading, not after. identities.csv is regenerated by
        # the seeder and otherwise sits in the working directory indefinitely,
        # so pointing a new tenant pair at an old checkout loads the previous
        # migration's users and reports success -- the command did what it was
        # told, with input nobody re-read.
        rows = read_identity_csv_domains(args.identities)
        mismatch = identity_domain_mismatch(rows, settings) if rows else ""
        if mismatch and not getattr(args, "force", False):
            print(f"REFUSING to load {args.identities}: it describes different "
                  f"tenants.\n  {mismatch}\n\n"
                  f"That file is probably left over from an earlier migration. "
                  f"Re-run the seeder (it writes a fresh one), point\n"
                  f"--identities at the right file, or pass --force if you "
                  f"really mean it.")
            sys.exit(1)

        n = db.load_identity_csv(args.identities)
        print(f"Loaded {n} identity mappings.")
    elif args.auto_map:
        # Same-localpart auto-mapping: convenient for lift-and-shift merges
        # where nobody is being renamed. Always review the output before use.
        src_users = list_domain_users(auth, "source", settings.source_domain)
        tgt_users = set(list_domain_users(auth, "target", settings.target_domain))
        pairs = []
        missing = []
        kept = []
        existing = ({r["source_email"].lower(): r["target_email"] for r in db.all_identities()
                     if r["entity_type"] in ("user", "left")} if db is not None else {})
        for s in src_users:
            candidate = (getattr(args, "target_prefix", None) or "") + s.split("@")[0] + "@" + settings.target_domain
            # An operator's own mapping stays (info@s -> nest@t, 2026-11-02): auto-map only
            # fills gaps and replaces a pointer at a benchmark's throwaway test account.
            prior = existing.get(s.lower())
            if prior and prior.lower() != candidate and not _is_test_target(prior):
                kept.append((s, prior))
                continue
            if candidate in tgt_users:
                pairs.append((s, candidate))
            elif getattr(args, "include_missing", False):
                # Map it anyway, so provision-users has something to create.
                #
                # Without this the two commands cannot start each other:
                # auto-map only pairs accounts that already exist on the
                # target, and provision-users only creates accounts already
                # in identity_map. A fresh target therefore maps 1 user of
                # 201 and then reports "nothing to create" -- correctly, and
                # uselessly. Seen exactly that: a target holding only
                # info@, mapped to source's info@, with 200 source accounts
                # invisible to both commands.
                pairs.append((s, candidate))
                missing.append(candidate)
            else:
                log.warning("no target account for %s (expected %s)", s, candidate)
        from db import bulk_seed_identities
        bulk_seed_identities(db, pairs)
        print(f"Auto-mapped {len(pairs)} of {len(src_users)} source users.")
        if getattr(settings, "source_auth", "admin") == "user":
            # Adminless: no source directory, so a colleague who never signed in is unknown and every share with them
            # was owed (t03-t05, 15 Dec 2026). The target's directory names them: same localpart, grants only.
            mapped = {s.lower() for s, _ in pairs} | set(existing)
            colleagues = [(t.split("@")[0] + "@" + settings.source_domain.lower(), t) for t in sorted(tgt_users)
                          if t.split("@")[0] + "@" + settings.source_domain.lower() not in mapped]
            with db.write() as c:
                c.executemany("INSERT OR REPLACE INTO colleague_map(source_email, target_email) VALUES(?,?)", colleagues)
            print(f"  {len(colleagues)} colleague(s) paired by the target's directory, for shares only.")
        for src, tgt in kept:
            print(f"  kept {src} -> {tgt} (an existing mapping, not a test account)")
        if missing:
            print(f"  {len(missing)} of them have no target account yet. "
                  f"They are mapped so `provision-users` can create them; "
                  f"until it does, migrating those users will fail.")
            print("  Creating them consumes a licence each -- run "
                  "`provision-users --tenant target --dry-run` first to see "
                  "the exact list.")
    print(f"Schema initialised at {settings.db_path}")


def _is_test_target(email: str) -> bool:
    """A benchmark arm's throwaway account (ab_transfer: <user>-ab<n>[t]-<MMDDHHMM>@<target>)."""
    import re
    return bool(re.search(r"-ab\d+t?-\d{8}@", email or ""))


METRICS_FLUSH_SEC = 15.0


_RUN_STARTED: "str | None" = None


def _run_label(settings, kind: str) -> dict:
    """Which run a metrics sample belongs to, and the domains it runs between."""
    global _RUN_STARTED
    if _RUN_STARTED is None:
        from datetime import datetime, timezone
        _RUN_STARTED = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"kind": kind, "pid": os.getpid(), "started_at": _RUN_STARTED,
            "source_domain": getattr(settings, "source_domain", None),
            "target_domain": getattr(settings, "target_domain", None)}


HEARTBEAT_SEC = float(os.getenv("MIGRATE_HEARTBEAT_SEC", "60"))


def _heartbeat(stop_event: threading.Event, interval: float = HEARTBEAT_SEC) -> None:
    """One line per active user a minute, in the 1:1 check's heartbeat shape, with the Drive rate
    limiters' current rates -- what oversight's stall check reads and the limiter sentinel judges.
    Daemon; never raises."""
    import progress
    while not stop_event.wait(interval):
        try:
            rates = {}
            try:
                import drive_engine
                for tenant, lim in list(drive_engine._PROJECT_LIMITERS.items()):
                    rates[f"drive{tenant.capitalize()}Rate"] = float(lim.rate)
            except Exception:      # noqa: BLE001
                pass
            for line in progress.heartbeat_lines(rates):
                log.info(line)
        except Exception:      # noqa: BLE001 - a missing heartbeat must never stop the work
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)


def _metrics_flusher(stop_event: threading.Event, db,
                     interval: float = METRICS_FLUSH_SEC, run: dict | None = None) -> None:
    """Copy this process's metrics into the ledger, so other processes can
    read them.

    Metrics live in the migrating process and every reader lives in another
    one -- webui_spa called METRICS.snapshot() from inside api_server, a
    process that issues no Drive calls, and rendered the resulting empty
    reservoir as though it were the run. Nothing was wrong with the metrics;
    they were simply being asked for in the wrong address space.

    Daemon, and must never raise: a failure to report progress is not a
    reason to stop making it.
    """
    import metrics as metrics_mod

    while not stop_event.wait(interval):
        try:
            payload = metrics_mod.METRICS.snapshot()
            try:
                import drive_engine
                payload["limiters"] = drive_engine.limiter_stats()
                payload["limiter_events"] = drive_engine.limiter_events()
            except Exception:      # noqa: BLE001
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)
            # Thread count is not pool occupancy. The metrics object receives
            # task entry/exit from run_batch and reports configured slots and
            # their current busy share separately.
            payload["workers_configured"] = payload.get("worker_slots_configured") or 0
            # What a perf test needs and nothing recorded: this process's resident
            # memory, which process it is (a pass split N ways has N writers), and
            # how often the mapping cache sent a lookup to SQL or evicted a user.
            payload["pid"] = os.getpid()
            payload["rss_mb"] = _rss_mb()
            payload["mappingCache"] = dict(getattr(db, "mapping_cache_stats", {}) or {})
            db.record_metrics(payload)
            if run:
                db.record_run_summary(run, payload)
        except Exception as exc:      # noqa: BLE001
            log.debug("metrics flush skipped: %s", exc)


def _rss_mb() -> float | None:
    """This process's resident memory now, in MB (Linux /proc; None elsewhere)."""
    try:
        with open(f"/proc/{os.getpid()}/status", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024, 1)
    except OSError:
        pass
    return None


@contextlib.contextmanager
def _registered(job_name: str, account_id):
    """Announce this run in active_jobs for as long as it lasts.

    main.py never did, so a migration started from the CLI was invisible in
    three separate places at once: the dashboard rendered a running tenant as
    "idle", job_admission's MAX_CONCURRENT_TENANT_JOBS could be exceeded
    because CLI runs did not count toward it, and config._concurrent_jobs --
    which divides the RAM budget between concurrent jobs -- sized every
    worker pool as though this run owned the machine alone.

    Admission is advisory here rather than enforcing. A CLI operator who has
    typed the command has decided; refusing at this point would strand
    someone at a terminal over a cap meant to stop the WEB UI from
    over-committing a box. It warns and proceeds, and still registers, so the
    other two problems are fixed either way.
    """
    import job_admission

    admitted = False
    try:
        # Adopt the slot our launcher reserved rather than booking a second
        # one. Started from the web UI a run is admitted twice -- once by
        # the API server before it spawns us, once here -- and one migration
        # then held both rows of a two-job cap.
        admitted, detail = job_admission.adopt_or_admit(account_id, job_name,
                                                        os.getpid())
        if not admitted and detail.startswith(job_admission.ALREADY_RUNNING):
            # Not the box's cap: another run is writing this account's ledger and target now (lesson 157).
            raise SystemExit(f"refused: {detail[len(job_admission.ALREADY_RUNNING):]}; stop it or wait for it")
        if detail.startswith(job_admission.FINISHED):
            raise SystemExit(f"refused: {detail}")
        if not admitted:
            log.warning("running anyway, but the machine is at its job "
                        "capacity (%s) -- worker pools are sized on the "
                        "assumption that they share it", detail)
    except Exception as exc:      # noqa: BLE001 - never block a run on this
        log.debug("could not register this run: %s", exc)
    try:
        yield
    finally:
        if admitted:
            try:
                job_admission.release_own(account_id, job_name)
            except Exception as exc:      # noqa: BLE001
                log.debug("could not release the job slot: %s", exc)


def _ensure_run_accounts(auth, db, settings, only=None, services=frozenset(), delta=False) -> None:
    """Every target account this run will write into -- its chosen users, or all of
    them -- created, and waited on until usable, before anything moves. In a catch-up, and for who is
    finished already in a full run, what was changed in the new Workspace since stays (lesson 225)."""
    wanted = {u.lower() for u in only} if only else None
    import people_left
    try:
        pairs = [(r["source_email"], r["target_email"]) for r in db.all_identities()
                 if (r["entity_type"] == "user" or people_left.waits(r))      # there may be a free licence by now
                 and (wanted is None or r["source_email"].lower() in wanted)]
        todo = set() if delta else {s for s, _ in _pass_user_pairs(db, settings, services, False, only)}
        for catch_up in (False, True):
            some = [p for p in pairs if (p[0] not in todo) == catch_up]
            if some:
                _ensure_target_accounts(auth, settings, some, db=db, catch_up=catch_up)
    except Exception as exc:      # noqa: BLE001 - each pass tries again for its own users
        log.warning("could not create the run's target accounts up front: %s", exc)


def _ensure_target_accounts(auth: AuthManager, settings: Settings,
                            pairs: list[tuple[str, str]], db=None, catch_up=False) -> set[str]:
    """Source-backed profile creation/sync before any per-user data pass.

    Existing mapped users are reconciled too. Returns the sources whose profile could
    not be reconciled; run_batch reports them and still migrates their data.
    External-IdP installations retain their AUTO_PROVISION_USERS opt-out.

    A `catch_up` leaves what they changed in the new Workspace: a name, a title, a photo, a licence taken away
    (lesson 225).
    """
    if not pairs or settings.dry_run or not settings.auto_provision_users:
        return set()
    import user_profiles
    db = db or MigrationDB(settings.db_path)
    result = user_profiles.sync_profiles(auth, db, settings, pairs, apply=True,
                                        create_missing=True, catch_up=catch_up, progress=log.info)
    try:
        # Advisory, like the profile itself: a photo is never worth holding a user's data.
        user_profiles.sync_photos(auth, db, settings, pairs, apply=True, catch_up=catch_up, progress=log.info)
    except Exception as exc:      # noqa: BLE001
        log.warning("profile photos not copied: %s", exc)
    created = [e for e, _ in result["created"]]
    # A minute first, in which Google's automatic licensing gets there before Bitport. Who is still refused then may be
    # refused for want of a licence (provision.mailbox_is_provisioned), so the long wait comes after giving them one.
    late = []
    if created:
        log.info("made %d account(s) in the new Workspace", len(created))
        late = _wait_until_usable(auth, created, timeout_s=60)
    failures = {email for email, _ in result["failed"]}
    # Whose mail came over had a licence: if there is none now, somebody took it away.
    targets = [t for s, t in pairs if t.strip().lower() not in failures
               and not (catch_up and "gmail" in db.services_done(s))]
    licensed = _license_run_accounts(settings, targets, db)
    if late:
        _wait_until_usable(auth, late)
    if licensed:
        _wait_until_mail(auth, licensed)
    return {source for source, target in pairs if target.strip().lower() in failures}


def _license_run_accounts(settings: Settings, emails: list[str], db=None) -> list[str]:
    """Give every target account this run writes into a licence, if it has none, of the
    SKU the tenant already uses. Live, mdharan.com: three accounts created for a pilot had
    no licence -- "Mail service not enabled", "must be signed up for Google Calendar",
    "Google Chat is turned off" -- and their mail was skipped. Returns the newly licensed."""
    import collections

    import tenant_inventory
    if not emails:
        return []
    try:
        held, err = tenant_inventory.licenses(settings, "target")
    except Exception as exc:      # noqa: BLE001 - never block a run on this
        log.warning("could not read the target's licences (%s); accounts left as they are", exc)
        return []
    if err:
        log.warning("could not read the target's licences (%s); accounts left as they are", err)
        return []
    held = {k.lower(): v for k, v in held.items()}
    skus = collections.Counter(v for v in held.values() if v)
    missing = [e for e in emails if not held.get(e.lower())]
    sku, done, why = skus.most_common(1)[0][0] if skus else None, [], "nobody there has one it could go by"
    if missing and not sku:
        log.warning("%d target account(s) have no licence and none on the tenant to copy: %s",
                    len(missing), ", ".join(missing[:10]))
    for e in missing if sku else ():
        ok, msg = tenant_inventory.assign_license(settings, "target", e, sku)
        (log.info if ok else log.warning)("licence for %s: %s", e, msg)
        if ok:
            done.append(e)
        else:
            why = "none is free" if "enough available licenses" in msg else f"Google's answer: {msg}"
    have = {e for e, sku in held.items() if sku} | {e.lower() for e in done}
    if db is not None:
        import people_left
        people_left.take_back(db, have)
    _say_who_has_no_licence(settings, db, have, [e for e in missing if e not in done], why)
    return done


def _say_who_has_no_licence(settings: Settings, db, held: set[str], without: list[str], why: str) -> None:
    """Without one an account has no Drive, email or calendar, and only somebody of the client's can add one: that stood in
    the log alone (lesson 277). Closed once nobody whose email is still to come lacks one."""
    import domain_rename
    import people_left
    try:
        if without:
            n, more = len(without), f" and {len(without) - 10} more" if len(without) > 10 else ""
            domain_rename._incident(settings.account_id, "licences", (
                f"{n} {'person has' if n == 1 else 'people have'} no licence in the new Workspace"), (
                f"{', '.join(without[:10])}{more}: Bitport could not give them one ({why}). Without a licence an account has no "
                "Drive, email or calendar, so nothing can be migrated into it. Add one for each of them, where the new Workspace "
                "was bought or under Billing on admin.google.com. The next catch-up then hands them out and goes on by itself."))
        elif db is not None and all(r["target_email"].lower() in held or "gmail" in db.services_done(r["source_email"])
                                    for r in db.all_identities() if (r["entity_type"] == "user" or people_left.waits(r)) and r["target_email"]):
            domain_rename._close(settings.account_id, ("licences",), "everybody in this migration has a licence now")
    except Exception as exc:      # noqa: BLE001 - a notice never stops a run
        log.warning("could not say who has no licence: %s", str(exc)[:200])


def _wait_until_mail(auth, emails: list[str], timeout_s: float = 900, every_s: float = 30,
                     sleep=time.sleep, now=time.monotonic) -> list[str]:
    """A licence switches Gmail on minutes later, not at once: wait, bounded, until each
    newly licensed account's mailbox answers. Those still refused are migrated anyway and
    show what they lack."""
    waiting = list(dict.fromkeys(emails))
    deadline = now() + timeout_s
    while waiting:
        still = []
        for e in waiting:
            try:
                auth.target_gmail(e).users().getProfile(userId="me").execute()
            except Exception:      # noqa: BLE001 - not yet
                still.append(e)
        waiting = still
        if not waiting or now() >= deadline:
            break
        log.info("waiting for %d newly licensed mailbox(es): %s", len(waiting), ", ".join(waiting[:5]))
        sleep(every_s)
    if waiting:
        log.warning("%d mailbox(es) still not enabled after %ds: %s",
                    len(waiting), int(timeout_s), ", ".join(waiting[:10]))
    return waiting


def _wait_until_usable(auth, emails: list[str], timeout_s: float = 600, every_s: float = 15,
                       sleep=time.sleep, now=time.monotonic) -> list[str]:
    """Wait, bounded, until each just-created target account can be used through delegation.

    Google refuses a brand-new account's token for a while (unauthorized_client) -- found
    live: Drive started one second after fiona@target2 was created and failed outright,
    while contacts and tasks for the same user, later in the same pass, went through.
    Each new account is probed with the same token-and-one-call check preflight uses.
    Returns the accounts still refused at the deadline; they are migrated anyway and fail
    visibly, rather than stopping everyone else's run.
    """
    waiting = list(dict.fromkeys(emails))
    deadline = now() + timeout_s
    while waiting:
        waiting = [e for e in waiting if not auth.verify_delegation("target", e)[0]]
        if not waiting or now() >= deadline:
            break
        log.info("waiting for %d new target account(s) to become usable: %s",
                 len(waiting), ", ".join(waiting[:5]))
        sleep(every_s)
    if waiting:
        log.warning("%d new target account(s) still refused after %ds: %s",
                    len(waiting), int(timeout_s), ", ".join(waiting[:10]))
    return waiting


def _reopen_lost_mappings(db, users) -> list:
    """Reopen a DONE user whose ledger says Drive items were copied but whose mappings for them are
    gone, so this run walks their Drive again. The walk adopts the copies already on the target
    (drive_engine._take_placed, folders included) instead of copying them twice. Live (account 3,
    2026-11-03): an A/B arm cleared it.department@'s mappings, the "copied" rows kept the user DONE,
    Drive was skipped, and the mail link scan blocked on links to its own files."""
    try:
        lost = db.lost_drive_mappings(users)
    except Exception as exc:      # noqa: BLE001 - a check, never a reason a run cannot start
        log.warning("could not check for lost Drive mappings (%s); continuing", str(exc)[:160])
        return []
    for user, n in lost:
        log.warning("[%s] %d copied Drive item(s) have lost their mapping; reopening the user so "
                    "this run adopts the copies and the links to them resolve", user, n)
        db.reopen_identity(user, services={"drive"})
    return lost


def _warn_if_ledger_is_stale(db, auth, pairs) -> None:
    """Refuse to start a run that would skip everything and call it success.

    id_mapping is authoritative, so a target account recreated since the
    ledger was written leaves every mapping naming something that no longer
    exists -- and the run skips all of it in seconds and reports done. That
    happened live on 2026-08-21: 200 accounts deleted, 200 recreated on the
    same addresses, 462,048 mappings left pointing at deleted items.

    One Directory call per user, once per run. Loud rather than automatic:
    forgetting 462,048 mappings means re-copying them, which is hours of
    someone's bandwidth and quota, and is not a decision to take silently on
    their behalf.
    """
    import ledger_verify

    try:
        report = ledger_verify.verify(db, auth.directory("target"), pairs)
    except Exception as exc:      # noqa: BLE001 - never block a run on the check
        log.warning("could not verify the ledger against the target (%s); "
                    "continuing", str(exc)[:160])
        return
    if not report.stale:
        return
    # Bitport handles this itself (operator, 2 Nov 2026): the mappings name items in accounts that
    # were deleted and recreated, so they are forgotten and their users reopened, and the run
    # copies them again into the new accounts. Before this, a warning was logged and the run went on
    # to skip them as already migrated -- a refusal raised in a worker process stops nothing.
    # The audit history is kept: it records that this was done and when.
    log.warning(
        "%d of %d user(s) have %s mapping(s) naming items in accounts that were recreated after "
        "the ledger was written; reopening them so they are copied again into the new accounts.",
        len(report.stale), report.checked, f"{report.stale_mappings:,}")
    for verdict in report.stale:
        log.warning("  reopened %s (%s mapping(s)): %s", verdict.source_user, verdict.mappings, verdict.reason)
    try:
        forgotten = ledger_verify.reopen(db, report, dry_run=False)
    except Exception as exc:      # noqa: BLE001 - only a failure to repair stops the run
        raise SystemExit(f"could not reopen the stale mappings ({exc}); nothing was copied") from exc
    log.warning("forgot %s stale mapping(s); the run copies them again", f"{forgotten:,}")


def _auto_repair(db, auth, settings) -> None:
    """Resolve what a run can resolve about its own failures, before anyone
    reads the total.

    A finished migration reported 119,600 failed items. 58,080 of those
    blamed grantees that had been deleted mid-run and exist again; roughly
    27,000 more were quota rejections whose grants had actually landed. The
    number an operator saw was therefore about six times the number that
    needed them, and a run whose Drive data was intact read as broken.

    Skipped when the operator turned it off, and never allowed to raise:
    a repair pass that can break the migration it follows is worse than no
    repair pass.
    """
    if not getattr(settings, "auto_repair", True):
        return
    try:
        import repair
        result = repair.run_all(db, auth, settings, apply=True)
        line = repair.summarise(result)
        if result.get("errors"):
            log.warning("post-run repair: %s", line)
        else:
            log.info("post-run repair: %s", line)
    except Exception as exc:      # noqa: BLE001
        log.warning("post-run repair skipped: %s", str(exc)[:200])


def _migrate_shared_drives(db, auth, settings, delta: bool = False) -> None:
    """Every shared drive in the tenant, as part of the run that owns the tenant.

    This was a separate button (Other services -> Shared drives) that nothing
    pressed for you: a whole-tenant migration finished "clean" with every
    shared drive still on the source unless someone remembered. Idempotent --
    SharedDriveMigrator goes on with a drive it has already mapped -- so a resumed run
    only creates what is still missing, and a catch-up (`delta`) follows what changed in it. Never fatal: what fails here is left
    FAILED for repair's `shared_drives` family to retry.
    """
    import shared_drives
    if not getattr(settings, "target_admin", "") or not (
            getattr(settings, "source_admin", "") or getattr(settings, "source_auth", "admin") == "user"):
        log.warning("shared drives skipped: SOURCE_ADMIN/TARGET_ADMIN not set")
        return
    for mig in shared_drives.migrators(auth, db, settings, delta):
        try:
            log.info("shared drives, as %s: %s", mig.admin_user, mig.migrate_all(all_drives=True))
        except Exception as exc:      # noqa: BLE001 - the per-user work is done, and one sign-in that ended is not the others'
            # An administrator without a Drive (any more) is on the record already: no warning in every catch-up.
            (log.info if no_service(exc) else log.warning)("shared drives, as %s, failed: %s -- repair retries them",
                                                           mig.admin_user, str(exc)[:200])


def _auto_processes() -> int:
    """Processes for this pass, from the box as it is now: its cores and RAM shared with
    every job running here (this one included -- it holds its admission slot already)."""
    import resources
    try:
        import job_admission
        # A verify or tally only reads (about 1% of a core, measured); it takes no core away.
        reads = {"verify", "verify-tenant", "user-tally", "tally", "discover"}
        jobs = len([j for j in job_admission.list_active() if j.get("job_name") not in reads]) or 1
    except Exception:      # noqa: BLE001 - no control plane (a bare CLI run): this job alone
        jobs = 1
    n = resources.auto_processes(concurrent_jobs=jobs)
    log.info("processes for this pass: %d (auto: %d job(s) sharing the box)", n, jobs)
    return n


def _run_pass(auth, db, settings, services, delta, delta_days, only) -> list[dict]:
    """One pass, in this process or split across several (MIGRATE_PROCESSES)."""
    n = int(getattr(settings, "migrate_processes", 0) or 0)
    if n <= 0 and settings is not None and not settings.dry_run and not os.getenv("MIGRATE_SHARD"):
        n = _auto_processes()
        eligible = len(_pass_user_pairs(db, settings, services, delta, only))
        bounded = min(n, max(eligible, 1))
        if bounded != n:
            log.info("processes for this pass capped from %d to %d: %d eligible user(s)",
                     n, bounded, eligible)
        n = bounded
    if n <= 1 or getattr(settings, "dry_run", False) or os.getenv("MIGRATE_SHARD"):
        return run_batch(auth, db, settings, services, delta=delta,
                         delta_days=delta_days, only=only)
    return _run_pass_in_processes(settings, services, delta, delta_days, only, n)


def _run_pass_in_processes(settings, services, delta, delta_days, only, n: int) -> list[dict]:
    """One pass split across n OS processes, each a disjoint slice of the users.

    The run is one Python process, and measured live it sat at ~1.1 of the box's
    cores: the interpreter lock, not Google, not the network. Threads cannot get
    past that; processes can. This process keeps the run's one admission slot,
    its PASS markers, its memory watchdog and its Stop: a Stop or a memory pause
    here is passed on to every child as SIGINT, and a child whose parent vanishes
    kills itself (_die_with_parent). Each child sizes its worker pool and its
    share of the learned project rate to 1/n (PROCESS_SHARE), and hands its
    per-user results back through a file.
    ponytail: metrics rows come from whichever child flushed last; a per-process
    tag on run_metrics would give the Metrics page one combined view.
    """
    import json
    import shutil
    import subprocess
    import tempfile

    tmp = tempfile.mkdtemp(prefix="migrate-shards-")
    base = [sys.executable, os.path.abspath(__file__)]
    if getattr(settings, "account_id", None):
        base += ["--account-id", str(settings.account_id)]
    procs = []
    for k in range(n):
        out = os.path.join(tmp, f"{k}.json")
        argv = base + ["run-shard", "--services", ",".join(sorted(services)), "--results", out]
        if delta:
            argv += ["--delta", "--days", str(delta_days)]
        for u in only or []:
            argv += ["--user", u]
        env = {**os.environ, "MIGRATE_SHARD": f"{k}/{n}", "PROCESS_SHARE": str(n),
               "SHARD_PARENT": str(os.getpid())}
        # glibc gives every thread its own 64 MB arena, and a mail pass allocates and frees ~2 MB
        # message buffers on 8 threads: 45 arenas held 2.2 GB of one shard's 3.5 GB (account 3, 9 Nov
        # 2026) and four shards filled 19 GB. Two arenas, and memory handed back when freed. It has
        # to be in the child's environment: glibc reads it at process start.
        env.setdefault("MALLOC_ARENA_MAX", "2")
        env.setdefault("MALLOC_TRIM_THRESHOLD_", "262144")
        procs.append((subprocess.Popen(argv, env=env), out, argv, env))
    log.info("pass %s split across %d processes", ",".join(sorted(services)), n)
    passed_on = False
    def wait_all(running):
        nonlocal passed_on
        while any(p.poll() is None for p, *_ in running):
            if not passed_on and (SHUTDOWN.is_set() or MEMORY_PAUSE.is_set()):
                for p, *_ in running:
                    if p.poll() is None:
                        p.send_signal(signal.SIGINT)
                passed_on = True
            time.sleep(1)

    def read(out):
        try:
            with open(out, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    wait_all(procs)
    results: list[dict] = []
    dead = []
    for p, out, argv, env in procs:
        got = read(out)
        if got is None:
            log.warning("a process of this pass left no results (rc=%s); its users are run again", p.returncode)
            dead.append((p.returncode, out, argv, env))
        else:
            results += got
    # A process that died (rc=-6, a native abort: a. -> b. 9 Dec 2026) took its users with it, and nothing retried
    # them: they stayed RUNNING and the run exited 0. Its slice is run once more (the ledger makes that a resume);
    # dying twice stops the run, so it reads as the crash it is.
    if dead and not (SHUTDOWN.is_set() or MEMORY_PAUSE.is_set()):
        again = [(subprocess.Popen(argv, env=env), out, argv, env) for _, out, argv, env in dead]
        wait_all(again)
        still = []
        for p, out, *_ in again:
            got = read(out)
            if got is None:
                still.append(p.returncode)
            else:
                results += got
        if still:
            shutil.rmtree(tmp, ignore_errors=True)
            raise RuntimeError(f"{len(still)} process(es) of the {','.join(sorted(services))} pass died twice "
                               f"(rc={still}); their users were not finished")
    shutil.rmtree(tmp, ignore_errors=True)
    return results


def _die_with_parent() -> None:
    """A shard whose parent is gone -- force-stopped, killed -- must not go on
    writing to the tenant alone, unstoppable from the Jobs page."""
    parent = int(os.getenv("SHARD_PARENT", "0") or 0)
    if not parent:
        return

    def watch() -> None:
        while True:
            if os.getppid() != parent:
                os.kill(os.getpid(), signal.SIGKILL)
            time.sleep(2)
    threading.Thread(target=watch, name="shard-parent", daemon=True).start()


def cmd_run_shard(args, settings: Settings, db: MigrationDB, auth: AuthManager):
    """One slice of one pass of a run split across processes. Registers nothing
    (the parent holds the run's admission slot) and writes its results where the
    parent reads them."""
    import json

    _die_with_parent()
    services = resolve_services(args.services)
    _enable_selected_services(settings, services)
    stop = threading.Event()
    threading.Thread(target=_metrics_flusher, args=(stop, db), name="metrics", daemon=True).start()
    try:
        results = run_batch(auth, db, settings, services, delta=args.delta,
                            delta_days=args.days, only=args.user)
        VERIFY.drain(lambda: SHUTDOWN.is_set())
    finally:
        stop.set()
    with open(args.results, "w", encoding="utf-8") as fh:
        json.dump(results, fh, default=str)


def _tenant_step(name: str, fn) -> None:
    """A once-per-run, tenant-level step. Never fatal: the per-user work is the
    run, and what fails here is logged and left for a re-run."""
    try:
        log.info("%s: %s", name, fn())
    except Exception as exc:      # noqa: BLE001
        log.warning("%s failed: %s -- a re-run retries it", name, exc)


def _ensure_target_chat_app(settings) -> str:
    """Chat lands on the target only through its project's Chat app, a console form with no API. Ask Chat first (one
    probe); fill the form (gcloud_browser_auth, signed in as the target admin) only when Google says the app is missing."""
    import admin_secrets
    import ensure_apis
    usable, why = ensure_apis.chat_app_configured(settings, "target")
    if usable is not False:
        return f"no change ({why})"
    import json
    project = json.load(open(settings.target_sa_key)).get("project_id", "")
    ok, detail = __import__("gcloud_browser_auth").configure_chat_app(
        admin_secrets.email_for("target", settings), admin_secrets.password_for("target"), project, timeout=180)
    if not ok:
        raise RuntimeError(f"the target's Chat app is not set up and could not be set up: {detail}")
    return f"configured the Chat app in {project}"


def _groups_due(db) -> bool:
    """A catch-up looks for new groups and rooms once a day (every group's members are read), and always when it is the
    last one after a domain switch, or when Google did not answer the last time. A Workspace without groups costs three
    lists, so it is asked every time."""
    try:
        last, unanswered = db.conn.execute("SELECT MAX(timestamp), MAX(status='FAILED' AND error_message LIKE '%exhausted % retries on %') "
                                           "FROM audit_log WHERE source_user='groups'").fetchone()      # resilience's words
    except Exception as exc:      # noqa: BLE001 - never stops a catch-up: the next one asks again
        log.warning("could not see when groups were last looked at: %s", exc)
        return False
    return not last or bool(unanswered) or os.getenv("MAIL_GAP_FINAL") == "1" or last < (
        datetime.now(timezone.utc) - timedelta(hours=20)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _before_passes(db, auth, settings, services: set, catch_up: bool = False) -> None:
    """Groups before Drive, rooms before Calendar -- each is what the per-user
    work after it points at. MIGRATE_GROUPS used to do nothing in a run at all:
    groups only moved when someone pressed a separate button, so every grant
    naming a group reached a target where the group did not exist. A catch-up
    brings only the groups, members and rooms added since (lesson 224)."""
    if "chat" in services and getattr(settings, "migrate_chat", False) and not catch_up:
        _tenant_step("chat app", lambda: _ensure_target_chat_app(settings))
    if getattr(settings, "migrate_groups", False):
        import groups_engine
        _tenant_step("groups", lambda: groups_engine.GroupMigrator(auth, db, settings).migrate(catch_up=catch_up))
    if "calendar" in services and getattr(settings, "migrate_resources", False):
        import calendar_resources
        _tenant_step("rooms", lambda: calendar_resources.ResourceMigrator(
            auth, db, settings).migrate(catch_up=catch_up))
    if catch_up:
        return
    if getattr(settings, "migrate_sso", False):
        # Inbound SAML profiles, recreated UNASSIGNED: assigning one is left to a
        # person, because a wrong assignment locks users out (sso.py).
        import sso
        _tenant_step("sso profiles", lambda: sso.SSOMigrator(auth, db, settings).migrate_profiles())
    if "contacts" in services and getattr(settings, "migrate_shared_contacts", False):
        # The domain's shared (external) contacts: the directory autocomplete, which no user owns.
        import shared_contacts as sc
        _tenant_step("shared contacts", lambda: sc.migrate(
            sc._http_for(settings, "source"), sc._http_for(settings, "target"), db,
            settings.source_domain, settings.target_domain, dry_run=settings.dry_run))


def _sync_calendar_subscriptions(db, auth, settings, only=None) -> None:
    """Re-follow the calendars each user followed but did not own. Last, because
    it needs every owner's calendar -- and its sharing -- already on the target."""
    import calendar_engine

    wanted = {u.lower() for u in only} if only else None
    total, off = 0, not_there(db.conn)
    for row in db.all_identities():
        src, tgt = row["source_email"], row["target_email"]
        if row["entity_type"] == "left" or not tgt or (src, "calendar") in off:
            continue
        if wanted is not None and src.lower() not in wanted:
            continue
        try:
            total += calendar_engine.CalendarMigrator(auth, db, settings, src, tgt).sync_subscriptions()
        except Exception as exc:      # noqa: BLE001 - one user's list never stops the rest
            log.warning("[%s] calendar subscriptions failed: %s", src, exc)
    log.info("calendar subscriptions re-followed: %d", total)


def _users_whose_drive_failed(results: list[dict]) -> list[str]:
    """Users a Drive pass attempted and failed: FAILED, with no Drive result. Not who has no Drive there: their email would
    wait for good (lesson 316)."""
    return sorted({r["source"] for r in results if r.get("status") == "FAILED"
                   and "drive" not in {**(r.get("services") or {}), **(r.get("no_access") or {})}})


def _start_link_inventory(auth, db, settings, only) -> threading.Thread:
    """Read every mailbox's text beside the Drive pass: which emails carry a Drive link, which file
    each names, and whether Gmail search would have found it (mail_dead_links.inventory_user). A
    daemon thread: it never raises into the run, and it stops when the run is stopped."""
    import mail_dead_links
    from gmail_engine import GmailMigrator
    users = [(r["source_email"], r["target_email"]) for r in db.all_identities()
             if r["entity_type"] == "user" and (not only or r["source_email"].lower() in only)]

    def go() -> None:
        for source, target in users:
            if SHUTDOWN.is_set():
                return
            try:
                mail_dead_links.inventory_user(GmailMigrator(auth, db, settings, source, target),
                                               workers=8, say=log.info)
            except futures.CancelledError:
                log.info("link inventory stopped; prior complete mailbox evidence retained")
                return
            except Exception as exc:      # noqa: BLE001 - the mail pass re-reads anything missing
                # No email there any more is no trouble, and the mail pass says it in words (lesson 329).
                (log.info if no_service(exc) else log.warning)("link inventory for %s did not finish: %s", source, exc)
    t = threading.Thread(target=go, name="link-inventory", daemon=True)
    t.start()
    log.info("link-email inventory started beside the Drive pass (%d mailboxes)", len(users))
    return t


def _repair_between_passes(db, auth, settings) -> None:
    """Between a Drive pass and whatever an ordered run does next.

    link_rewrite.py leaves an id it cannot map exactly as it found it -- never
    corrupted, but a message whose only Drive link points at a file that
    permanently failed to copy keeps that link pointed at the SOURCE tenant
    forever, because _auto_repair (like the API's own automatic follow-on) only
    runs once, after the WHOLE ordered run exits. By then the mail pass has
    already read whatever id_mapping existed when it started.

    Deliberately narrower than a full repair.run_all: only the two families that
    are safe to touch mid-run because neither writes identity_map.status --
    acl_reconcile/acl_repair (grant-level; the file and its mapping already
    exist) and the drive-straggler retry (this pass boundary is the one place
    calling it is provably safe: run_batch has fully drained, so no other
    thread is touching the same user's status right now). The false-done /
    stale-user / stale-grantee families in run_all are end-of-run housekeeping
    about a run's FINAL state and do not belong here.

    Same rule as _auto_repair: never allowed to raise, and skipped by the same
    setting.
    """
    if not getattr(settings, "auto_repair", True):
        return
    try:
        import repair
        stranded = repair.stranded_drive_users(db)
        if stranded:
            dr = repair.retry_drive_stragglers(auth, db, settings, apply=True,
                                               users=stranded)
            log.info("between passes: retried %d/%d drive straggler(s), %d error(s)",
                     dr["retried"], dr["attempted"], len(dr["errors"]))
        if repair.survey(db).get("acl_quota"):
            import acl_reconcile
            import acl_repair
            stats = acl_reconcile.reconcile(auth, db, settings, dry_run=False)
            applied = acl_repair.repair_until_settled(auth, db, settings)
            log.info("between passes: acl reconciled=%s reapplied=%s",
                     stats.get("resolved", 0), applied.get("applied", 0))
    except Exception as exc:      # noqa: BLE001 - advisory; must never break the run
        log.warning("between-passes repair skipped: %s", str(exc)[:200])


def cmd_repair(args, settings: Settings, db: MigrationDB,
               auth: "AuthManager") -> int:
    """Survey the failure families a run left behind, and fix the fixable.

    A finished run's failure count is not one number. Live on 201 users it
    was 119,600 across three causes needing three different responses, and
    reported as a single red figure that made a migration whose Drive data
    was intact look broken.
    """
    import repair

    survey = repair.survey(db)
    print(f"{survey['total']:,} failed item(s) recorded")
    print()
    named = 0
    for key, label in (
            ("acl_no_account",
             "ACL grants refused because the grantee had no account"),
            ("acl_quota", "ACL grants refused for quota"),
            ("gmail_invalid_label",
             "Gmail messages rejected as \"Invalid label\""),
            ("user_stale",
             "users that failed to start and have since migrated"),
            ("false_done",
             "users marked done that migrated nothing")):
        if survey[key]:
            named += survey[key]
            print(f"  {survey[key]:>9,}  {label}")
    other = survey["total"] - named
    if other > 0:
        print(f"  {other:>9,}  other / unclassified")
    if not survey["total"]:
        return 0

    print()
    if survey["gmail_invalid_label"]:
        print("Gmail label failures are repaired at their source: "
              "sync_labels() now drops mappings whose target label no longer "
              "exists and re-creates them, so the next migrate or delta pass "
              "carries these messages. No action needed here.")

    if not args.apply:
        print()
        print("Nothing changed. Re-run with --apply to fix what can be fixed.")
        return 1

    # Through run_all, the same entry point cmd_migrate uses when a run
    # finishes. This once had its own copy of the fix-up sequence, and the
    # copies drifted immediately: the false-DONE demotion was added to
    # run_all and `repair --apply` silently kept reporting the finding
    # without ever applying it. One path, so manual and automatic repair
    # cannot mean different things.
    result = repair.run_all(db, auth, settings, apply=True)
    print()
    print(repair.summarise(result))
    if result.get("errors"):
        return 1
    return 0


def cmd_verify_ledger(args, settings: Settings, db: MigrationDB,
                      auth: "AuthManager") -> int:
    """Does the ledger still describe the tenant?

    id_mapping is authoritative -- anything with a mapping is skipped on a
    resume -- and nothing ever checked that the target item still exists.
    See ledger_verify for the incident that made this necessary.
    """
    import ledger_verify

    identities = [(r["source_email"], r["target_email"])
                  for r in db.identity_pairs()]
    if not identities:
        log.error("no identity mappings; run init-db --auto-map first")
        return 2

    directory = auth.directory("target")
    spot = None
    if args.spot_check:
        def spot(target_user: str, target_id: str) -> bool:
            try:
                auth.target_drive(target_user).files().get(
                    fileId=target_id, fields="id",
                    supportsAllDrives=True).execute()
                return True
            except Exception as exc:      # noqa: BLE001
                return status_of(exc) != 404

    report = ledger_verify.verify(db, directory, identities, spot_check=spot)
    print(report.as_text())

    # Separate from the mapping check, and invisible to it: a user whose
    # mappings were already forgotten has nothing left for verify() to
    # compare, so a stale DONE status reads as perfectly healthy while
    # dropping the user from every dispatch.
    orphaned = ledger_verify.orphans(db)
    if orphaned:
        total = sum(r["migrated"] for r in orphaned)
        print(f"\n{len(orphaned)} user(s) are marked DONE with no mappings "
              f"left, but their audit records {total:,} migrated item(s) -- "
              f"they will be skipped by every run until reopened:")
        for r in orphaned[:10]:
            print(f"  {r['source_email']}: {r['migrated']:,} item(s) "
                  f"in the audit, 0 mappings")
        if len(orphaned) > 10:
            print(f"  ... and {len(orphaned) - 10} more")

    if not report.stale and not orphaned:
        return 0

    n = ledger_verify.reopen(db, report, dry_run=not args.reopen)
    ledger_verify.reopen_orphans(db, orphaned, dry_run=not args.reopen)
    if args.reopen and orphaned:
        print(f"Re-opened {len(orphaned)} user(s) whose status claimed they "
              f"were finished.")
    if args.reopen:
        print(f"\nForgot {n:,} stale mapping(s). The next migrate run will "
              f"copy those items again. Audit history was left intact.")
    else:
        print(f"\n{n:,} mapping(s) would be forgotten. Re-run with --reopen "
              f"to apply, after confirming the target accounts are the ones "
              f"you intend to migrate into.")
    return 1


def cmd_provision_users(args, settings: Settings, db: MigrationDB,
                        auth: AuthManager):
    """
    Create missing accounts for the identities already in identity_map.

    `migrate` now does this too, automatically, but only for the target
    side and only as a side effect of a run that is about to write into
    those accounts anyway (see _ensure_target_accounts). This command
    remains the deliberate, standalone way to do it: it can provision
    either side, previews with --dry-run before spending a licence on
    anything, and works with no migration in flight at all. It only ever
    Target names and supported metadata are read from the source and checked
    after updates; existing mapped target profiles are reconciled too.
    """
    import provision

    rows = [r for r in db.all_identities() if r["entity_type"] == "user"]
    if not rows:
        print("identity_map is empty — run init-db first.")
        return

    which = args.tenant
    emails = sorted({r["source_email"] if which == "source" else r["target_email"]
                     for r in rows})
    domain = (settings.source_domain if which == "source"
              else settings.target_domain)

    wrong = [e for e in emails if not e.endswith("@" + domain)]
    if wrong:
        # A typo in identity_map should not become an account in a domain
        # nobody meant to touch.
        sys.exit(f"REFUSING: these addresses are not in {domain}: {wrong[:5]}")

    print(f"Tenant : {which} ({domain})")
    print(f"Accounts in identity_map: {len(emails)}")
    if args.dry_run:
        print("DRY RUN — nothing will be created\n")
    else:
        print("\nThis creates real accounts, which consume licences.")
        if not args.yes and input("Type the domain to confirm: ").strip() != domain:
            print("Aborted.")
            return

    import job_admission
    admitted, detail = job_admission.adopt_or_admit(settings.account_id, "provision-users", os.getpid())
    if not admitted:
        sys.exit(detail)
    try:
        if which == "target":
            import user_profiles
            pairs = [(r["source_email"], r["target_email"]) for r in rows]
            result = user_profiles.sync_profiles(auth, db, settings, pairs,
                apply=not args.dry_run, create_missing=True)
        else:
            directory = auth.directory(which, writable=not args.dry_run)
            result = provision.ensure_users(directory, emails, dry_run=args.dry_run)
        provision.report(result, dry_run=args.dry_run)
        if result["failed"]:
            sys.exit(1)
    finally:
        if not getattr(args, "launcher_admitted", False):
            job_admission.release(settings.account_id, "provision-users")


def identity_domain_mismatch(rows, settings: Settings) -> str:
    """
    Does identity_map describe the tenants we are configured for?

    A migration.db outlives the run that created it. Point the same directory
    at a second tenant pair and the old identity_map is still there, so every
    command silently operates on the *previous* migration's users -- preflight
    impersonates accounts in a tenant nobody is migrating any more and reports
    a wall of authentication failures that have nothing to do with the current
    setup. Cheap to detect, and invisible if you do not.
    """
    src = (settings.source_domain or "").strip().lower()
    tgt = (settings.target_domain or "").strip().lower()
    if not src or not tgt:
        return ""

    def domains(field):
        return {r[field].split("@")[-1].lower() for r in rows if r[field]}

    have_src, have_tgt = domains("source_email"), domains("target_email")
    bad_src = have_src - {src}
    bad_tgt = have_tgt - {tgt}
    if not bad_src and not bad_tgt:
        return ""

    parts = []
    if bad_src:
        parts.append(f"source addresses are in {', '.join(sorted(bad_src))} "
                     f"but SOURCE_DOMAIN is {src}")
    if bad_tgt:
        parts.append(f"target addresses are in {', '.join(sorted(bad_tgt))} "
                     f"but TARGET_DOMAIN is {tgt}")
    return "; ".join(parts)


def cmd_preflight(args, settings: Settings, db: MigrationDB, auth: AuthManager):
    """Verify DWD on both tenants for every mapped user before doing real work."""
    rows = db.all_identities()
    if not rows:
        print("identity_map is empty — run init-db first.")
        return

    mismatch = identity_domain_mismatch(rows, settings)
    if mismatch:
        print(f"REFUSING: identity_map does not match this configuration.\n"
              f"  {mismatch}\n\n"
              f"This database was built for a different tenant pair. Testing "
              f"those accounts would tell you nothing about the tenants you\n"
              f"are set up for now. Either point MIGRATION_DB at a fresh file, "
              f"or reload the map:\n"
              f"    python3 main.py init-db --identities identities.csv\n"
              f"    python3 main.py init-db --auto-map")
        sys.exit(1)

    # API enablement before delegation. They are separate gates in separate
    # consoles and a granted scope does not switch an API on -- this project
    # ran a full seeding pass with 17/17 DWD scopes live and People/Tasks
    # never enabled, producing zero contacts and zero tasks while reporting
    # success. Checking here costs one call per API and catches it before a
    # multi-hour run rather than inside one.
    try:
        import ensure_apis

        for tenant in ("source", "target"):
            res = ensure_apis.ensure(settings, tenant, do_enable=False)
            if res.get("disabled"):
                print(f"\nWARNING: {tenant} project {res['project']} has "
                      f"DISABLED API(s): {', '.join(res['disabled'])}")
                print("Calls to these fail with SERVICE_DISABLED no matter "
                      "what DWD grants.")
                print(ensure_apis.advice(res["project"], res["disabled"]))
                print()
    except Exception as exc:  # noqa: BLE001 - advisory; never block preflight
        log.debug("API enablement check skipped: %s", exc)

    failures = 0
    for r in rows:
        ok_s, msg_s = auth.verify_delegation("source", r["source_email"])
        ok_t, msg_t = auth.verify_delegation("target", r["target_email"])
        flag = "OK  " if (ok_s and ok_t) else "FAIL"
        print(f"[{flag}] {r['source_email']} -> {r['target_email']}")
        if not ok_s:
            print(f"        source: {msg_s}")
            failures += 1
        if not ok_t:
            print(f"        target: {msg_t}")
            failures += 1
    print(f"\nPreflight complete: {failures} problem(s).")
    if failures:
        sys.exit(1)


def _discovery_workers(settings) -> int:
    return int(os.getenv("DISCOVERY_WORKERS", "0") or 0) or settings.user_workers


def cmd_discover(args, settings: Settings, db: MigrationDB, auth: AuthManager):
    rows = db.all_identities()
    users = [r["source_email"] for r in rows]
    if args.user:
        users = [u for u in users if u in {x.lower() for x in args.user}]

    totals = {"files": 0, "folders": 0, "bytes": 0}
    # Its own count, not the migration's: discovery is read-bound (the ~200/s
    # read pool), migration write-bound, and sizing one from the other left
    # discovery's headroom unused. DISCOVERY_WORKERS is the discover action's
    # per-run setting; unset, it is the migration's count as before.
    with futures.ThreadPoolExecutor(max_workers=_discovery_workers(settings)) as pool:
        jobs = {
            pool.submit(scan_user, auth, db, settings, u, args.include_mail): u
            for u in users
        }
        for fut in futures.as_completed(jobs):
            u = jobs[fut]
            try:
                stats = fut.result()
                print_report(stats)
                totals["files"] += stats["file_count"]
                totals["folders"] += stats["folder_count"]
                totals["bytes"] += stats["total_bytes"]
            except Exception as exc:  # noqa: BLE001
                log.error("discovery failed for %s: %s", u, exc)

    if not args.user:      # a whole-tenant scan also counts the shared drives (read-only, as the admin and members)
        from discovery import scan_shared_drives
        try:
            drives = scan_shared_drives(auth, db, settings)
            print(f"\n=== Shared drives: {len(drives)}, "
                  f"{sum(d['file_count'] for d in drives):,} files, {sum(d['total_bytes'] for d in drives) / 1e9:.1f} GB ===")
        except Exception as exc:      # noqa: BLE001
            log.error("shared-drive discovery failed: %s", exc)

    print("\n=== Tenant totals ===")
    print(f"  Files   : {totals['files']:,}")
    print(f"  Folders : {totals['folders']:,}")
    print(f"  Size    : {totals['bytes'] / 1024**4:.3f} TB")
    days = totals["bytes"] / (750 * 1024**3 * max(1, settings.user_workers))
    print(f"  Floor on wall-clock from the 750 GB/user/day cap: "
          f"~{days:.1f} day(s) at {settings.user_workers} concurrent users")


# Everything `migrate` can run per user. Shared Drives are absent on purpose:
# they belong to no user, are driven as an admin, and are run by
# shared_drives.py -- putting them here would make them run 141 times.
PER_USER_SERVICES = ("drive", "gmail", "calendar", "chat", "contacts", "tasks", "keep")


def resolve_services(raw: str) -> set[str]:
    """
    Parse --services, expanding `all`.

    `all` means every per-user service, and selecting a service turns its
    feature flag on. That is the point: someone asking for the full scope
    should not then discover that two of the six silently did nothing because
    a MIGRATE_* variable was unset. The scopes still have to be granted, and
    preflight says so by name when they are not.
    """
    services = {s.strip().lower() for s in raw.split(",") if s.strip()}
    if "all" in services:
        services.discard("all")
        services |= {s for s in PER_USER_SERVICES if s != "chat" or config.chat_by_default()}
    unknown = services - set(PER_USER_SERVICES)
    if unknown:
        sys.exit(f"unknown service(s): {', '.join(sorted(unknown))}. "
                 f"Valid: {', '.join(PER_USER_SERVICES)}, or 'all'.")
    return services


def _enable_selected_services(settings: Settings, services: set[str]) -> None:
    """Turn on the feature flag for each service actually selected.

    Shared by migrate and delta because keeping two copies is what broke it:
    cmd_delta set migrate_chat and stopped, so `--services all` ran drive,
    gmail, calendar and chat while contacts and tasks were silently skipped
    -- and uma's two failed task lists went unretried for exactly that
    reason. resolve_services' own docstring promises the opposite: asking
    for the full scope must not leave services doing nothing because a
    MIGRATE_* variable was unset.
    """
    # Not one the parent run switched off because the tenant has not granted its
    # scope (fidelity.drop_ungranted): re-enabling it would fail every call.
    import fidelity
    off = fidelity.dropped()
    if "chat" in services and "MIGRATE_CHAT" not in off:
        # Chat is a first-class service: selecting it opts the run in. That
        # widens the scopes (chat.spaces/chat.messages) and enables the
        # engine's import pass. See config.py for the fidelity caveat.
        settings.migrate_chat = True
    if "contacts" in services and "MIGRATE_CONTACTS" not in off:
        settings.migrate_contacts = True
    if "tasks" in services and "MIGRATE_TASKS" not in off:
        settings.migrate_tasks = True
    if "keep" in services and "MIGRATE_KEEP" not in off:
        settings.migrate_keep = True
    if getattr(settings, "source_auth", "admin") == "user":
        # Adminless: Keep is read only as the source's admin (config.USER_AUTH_OFF); choosing it can't turn it on. Nor is
        # it asked for: every run of everything ended with "keep: 0 items" among the services that moved nothing.
        settings.migrate_keep = False
        services.discard("keep")


# The order an --ordered run takes its services in, and why.
#
# Drive for EVERY user before any mail. Rewriting a link needs the target id of
# the file it names, and a link in one mailbox names whoever owned the file, so
# "this user's Drive has run" is the wrong condition: mail read while another
# user's Drive is still to come keeps that link pointed at the source tenant
# permanently -- the message is then in the ledger and every later pass skips
# it -- and the run still reports success. One interleaved pass cannot promise
# that; separate passes can. The engine's own guard only asks whether ANY Drive
# has migrated, which the first user to finish satisfies.
# Only mail and calendar carry Drive links that get rewritten, so only they must
# wait for every user's Drive. Contacts, tasks and chat never read id_mapping, so
# they run alongside Drive instead of queueing behind mail for the whole run.
# Drive first (every link names a Drive file), then mail, then everything else --
# calendar's links resolve against the Drive pass the same way mail's do. Every
# account the run needs is created before the first pass (_ensure_run_accounts).
ORDERED_PASSES = (("drive",), ("gmail",), ("calendar", "contacts", "tasks", "keep", "chat"))


def ordered_passes(services: set[str]) -> list[set[str]]:
    """The selected services, split into ORDERED_PASSES, empty passes dropped."""
    return [set(p) & services for p in ORDERED_PASSES if set(p) & services]


def _source_guard_baseline(auth, db, settings) -> None:
    """Counts of everything on a protected source, before anything moves -- once per
    pair; the API's source guard compares against it while the migration is open
    (source_guard.py). Never stops a run: a baseline that cannot be taken is logged."""
    import domain_guard
    if settings.dry_run or not domain_guard.is_protected(settings.source_domain or ""):
        return
    try:
        import source_guard
        if source_guard.snapshot_taken(db):
            return
        got = source_guard.snapshot(auth, settings, db)
        print(f"SOURCE GUARD: counted the source before anything moves -- {got['users']} "
              f"user(s), {got['files']} Drive file(s)", flush=True)
    except Exception as exc:      # noqa: BLE001
        log.warning("source guard: could not count the source beforehand: %s", exc)


def cmd_migrate(args, settings: Settings, db: MigrationDB, auth: AuthManager):
    services = resolve_services(args.services)
    _enable_selected_services(settings, services)
    def after(results):
        if getattr(args, "verify_after", False):
            # Every user this run touched, checked one to one against the target.
            import verify_sample
            from resilience import retry_on_google_error
            users = sorted({r["source"] for r in results if r.get("source")})
            verify_sample.run_and_save(
                auth, db, settings, users, tuple(sorted(services)),
                retry=retry_on_google_error(max_retries=settings.max_retries), progress=lambda m: print(m, flush=True))
        # Account-wide repair stays inside the admission slot on a whole-tenant run.
        if not args.user:
            _auto_repair(db, auth, settings)
    _source_guard_baseline(auth, db, settings)
    results = _run_with_memory_pause(
        auth, db, settings, services, delta=False, delta_days=0,
        only=args.user,
        passes=ordered_passes(services) if getattr(args, "ordered", False) else None,
        after=after)
    _print_batch_summary(results, services)


def cmd_delta(args, settings: Settings, db: MigrationDB, auth: AuthManager):
    """
    Module 6: incremental catch-up pass.

    Run this repeatedly in the days between the bulk copy and the cutover, and
    once more immediately after the cutover window closes.
    """
    # resolve_services, exactly as cmd_migrate does. Splitting the string
    # here instead left `all` -- which is this subcommand's DEFAULT -- as the
    # literal service name "all", matching nothing. Every user was dispatched,
    # ran no service, finished in 0.0s with an empty result, and the run
    # reported success: 201 users "migrated" in about a second, with 88 known
    # failures untouched. It also skipped the unknown-service check, so a
    # typo'd name did nothing quietly rather than exiting.
    services = resolve_services(args.services)
    _enable_selected_services(settings, services)
    _source_guard_baseline(auth, db, settings)
    results = _run_with_memory_pause(
        auth, db, settings, services, delta=True, delta_days=args.days,
        only=args.user,
        passes=ordered_passes(services) if getattr(args, "ordered", False) else None)
    _print_batch_summary(results, services)


def cmd_mirror(args, settings: Settings, db: MigrationDB, auth: AuthManager) -> int:
    """One mirror cycle, or a person's answer to the deletions a cycle held.

    Both run as the job named "mirror", so an answer never lands mid-cycle. The
    pair's settings are read here, from the control plane, not passed in: a cycle
    that waited in the queue runs with what the page says now. Exits 0 unless the
    cycle could not run at all -- an item that failed is kept for the next cycle,
    and a non-zero exit reads as a crash to run_watch."""
    import mirror
    import mirror_scheduler as ms

    aid = getattr(settings, "account_id", None)
    with _registered("mirror", aid):
        if args.decide:
            out = mirror.decide_held(auth, db, args.decide)
            ms.set_paused(aid, False)
            print("MIRROR " + json.dumps({"decision": args.decide, **out}), flush=True)
            return 0
        cfg = ms.get_settings(aid)
        import background_delta as bg
        background = bg.config(aid)
        if background.get("background"):
            bg.install(settings)
        out = mirror.Cycle(auth, db, settings, deletion_mode=cfg["deletion_mode"],
                           cap_pct=cfg["cap_pct"], deletions_paused=cfg["deletions_paused"],
                           on_hold=lambda n, cap: ms.hold_deletions(aid, n, cap),
                           only=cfg.get("users"),
                           services=set(os.getenv("MIRROR_SERVICES", "").split(",")) - {""} or None,
                           workers=1 if background.get("background") else None,
                           check_users=not background.get("background")).run()
        if background.get("background"):
            bg.finish(aid, db, out, getattr(settings, "_follow_observation", None))
    print("MIRROR " + json.dumps({k: out.get(k) for k in (
        "status", "cycle", "seconds", "calls", "counts", "deletions", "conflicts")}), flush=True)
    for line in out.get("errors") or []:
        print(f"  ! {line}", flush=True)
    for line in out.get("unknown") or []:
        print(f"  ? {line}", flush=True)
    return 1 if out["status"] == "failed" else 0


def cmd_restore_direct_grants(args, settings: Settings, db: MigrationDB,
                              auth: AuthManager) -> int:
    """repair.restore_direct_grants, for every finished user or --user ones."""
    import repair
    out = repair.restore_direct_grants(auth, db, settings, apply=not settings.dry_run,
                                       users=args.user, stop=SHUTDOWN,
                                       progress=lambda m: print(m, flush=True))
    print(f"Checked {out['items']:,} item(s) of {out['users']} user(s)"
          f"{' (stopped early)' if SHUTDOWN.is_set() else ''}: "
          f"{out['unreadable']:,} unreadable, "
          f"{out['mixed']:,} direct grant(s) under an inherited one, "
          f"{out['granted']:,} put back, {out['failed']:,} failed.")
    return 0


def cmd_syncacls(args, settings: Settings, db: MigrationDB,
                 auth: AuthManager) -> int:
    """
    Give every migrated file and folder its own shares again, as the copy
    pass does. Idempotent: creating a grant that already exists is a no-op.
    """
    from drive_engine import DriveMigrator
    from resilience import DailyQuotaGuard

    rows = [r for r in db.all_identities() if r["entity_type"] == "user"]
    if args.user:
        want = {u.lower() for u in args.user}
        rows = [r for r in rows if r["source_email"] in want]

    print("Recreating share access on the target")
    applied = synced = users_done = 0
    for r in rows:
        # main.py installs the SIGINT/SIGTERM handler for every subcommand
        # (see _install_signal_handlers), so a Stop against this run DOES
        # reach the process and DOES log "signal received" -- but nothing
        # here ever looked at the flag it sets. Live: three separate stop
        # attempts against a running syncacls each landed (the log proved
        # it), and the loop kept walking users regardless, because this
        # was the one command in main.py never wired to SHUTDOWN. Every
        # migrate/delta engine already checks this per item; a maintenance
        # command that walks 300 users for hours needs it just as much.
        if SHUTDOWN.is_set():
            print(f"\nStopping early -- {users_done} of {len(rows)} user(s) synced. "
                  "Re-run to pick up where this left off.")
            break
        src, tgt = r["source_email"], r["target_email"]
        mapped = db.conn.execute(
            "SELECT source_id, target_id FROM id_mapping "
            "WHERE source_user=? AND type IN ('file','folder') ORDER BY source_id",
            (src,),
        ).fetchall()
        if not mapped:
            print(f"  {src:<40} nothing mapped")
            continue
        if settings.dry_run:
            print(f"  {src:<40} WOULD sync {len(mapped)} items")
            synced += len(mapped)
            continue
        quota = DailyQuotaGuard(db, tgt, settings.effective_upload_cap())
        migrator = DriveMigrator(auth, db, settings, src, tgt, quota)
        per = 0
        for i, row in enumerate(mapped, start=1):
            # Per-item, not just per-user: a single user's mapped set can be
            # thousands of files, and a Stop that only takes effect at the
            # next USER boundary is the exact "sat unresponsive for minutes"
            # failure shutdown_requested()'s own docstring describes for
            # ChatMigrator, one level up.
            if SHUTDOWN.is_set():
                print(f"    stopping mid-user ({i - 1}/{len(mapped)} items "
                      f"done for {src})")
                break
            try:
                per += migrator.reapply_acls(row["source_id"], row["target_id"])
            except Exception as exc:  # noqa: BLE001
                print(f"    ! {row['source_id']}: {exc}")
            if i % 100 == 0:
                print(f"    {src} {i}/{len(mapped)} items ...", flush=True)
        applied += per
        synced += len(mapped)
        users_done += 1
        print(f"  {src:<14} {len(mapped):>5} items, {per} grants applied")
    print(f"\nApplied {applied} grants across {synced} mapped items.")
    return 0


def cmd_status(args, settings: Settings, db: MigrationDB, auth: AuthManager):
    """Is anything running, how far has it got, and is the box coping?

    Deliberately NOT cmd_report: that prints every user and every failure,
    which answers a different question and buries this one.
    """
    import run_status

    print(run_status.render(
        run_status.snapshot(db, account_id=settings.account_id)))


def cmd_report(args, settings: Settings, db: MigrationDB, auth: AuthManager):
    rows = db.all_identities()
    print(f"{'SOURCE':<38}{'TARGET':<38}{'STATUS':<16}")
    print("-" * 92)
    for r in rows:
        print(f"{r['source_email']:<38}{r['target_email']:<38}{r['status']:<16}")

    print("\n=== Per-user item counts ===")
    for r in rows:
        s = db.summary(r["source_email"])
        if not s:
            continue
        line = ", ".join(f"{k}={v['count']}" for k, v in sorted(s.items()))
        print(f"  {r['source_email']}: {line}")

    print("\n=== Failures ===")
    total_failed = 0
    for r in rows:
        fails = db.failed_items(r["source_email"])
        total_failed += len(fails)
        for f in fails[: args.max_failures]:
            print(f"  {r['source_email']} {f['item_type']} {f['item_id']}: "
                  f"{(f['error_message'] or '')[:120]}")
        if len(fails) > args.max_failures:
            print(f"  ... and {len(fails) - args.max_failures} more for "
                  f"{r['source_email']}")
    print(f"\nTotal failed items: {total_failed}")


def cmd_tally(args, settings: Settings, db: MigrationDB, auth: AuthManager):
    """Count what BOTH tenants hold and spot-check a sample; see tally.py.

    Read-only on both tenants. The result is stored in the ledger, where the
    next run report reads it as the fidelity benchmarks.
    """
    import tally
    from resilience import retry_on_google_error

    out = tally.run(
        settings, db, auth, users=args.user, sample_users=args.sample_users,
        samples=args.samples, deep=not args.counts_only,
        workers=min(max(1, settings.user_workers), 8),
        retry=retry_on_google_error(max_retries=settings.max_retries))
    print("\n=== Tenant tally ===")
    for name, v in out["services"].items():
        par = "not measured" if v["parity"] is None else f"{v['parity'] * 100:.2f}%"
        print(f"  {tally.LABEL[name]:<16} source {v['source']:>9,}  skipped {v['skipped']:>7,}  "
              f"target {v['target']:>9,}  parity {par}")
    for label, key in (("checksum failures", "checksumFailures"), ("share grants preserved", "aclFidelity"),
                       ("grants that should not exist", "extraGrants"),
                       ("modified times preserved", "timestampsPreserved")):
        v = out.get(key)
        print(f"  {label:<30} {'not measured' if v is None else v}")
    if out["users"]["unreachable"]:
        print(f"  {len(out['users']['unreachable'])} user(s) have no usable target account")


def cmd_backfill_services(args, settings: Settings, db: MigrationDB,
                          auth: AuthManager):
    """
    Record which services a pre-`services_done` ledger actually completed.

    Needed because `status` used to be per-user: a ledger left DONE by a
    Drive-only run cannot say so, and the per-service skip check then has to
    assume *everything* ran. Stating the truth once here unblocks the services
    that genuinely have not run, without re-migrating the one that has.

    Verified against the ledger rather than trusted: a service is only
    backfilled for a user who has SUCCESS rows of the matching item types, so
    a wrong --services cannot mark work done that never happened.
    """
    changed = skipped = 0
    for r in db.all_identities():
        if r["entity_type"] != "user" or r["status"] != "DONE":
            continue
        # summary() keys are "<item_type>:<status>", so a bare item type never
        # matches. Only SUCCESS counts as evidence -- a user whose entire Drive
        # phase failed must not be recorded as having completed it.
        proven = _services_proven(db, r["source_email"])
        confirmed = [s for s in args.services if s in proven]
        missing = sorted(set(args.services) - set(confirmed))
        if missing:
            print(f"  {r['source_email']}: no ledger evidence for "
                  f"{','.join(missing)} — not backfilled")
            skipped += 1
        if confirmed:
            db.mark_services_done(r["source_email"], confirmed)
            print(f"  {r['source_email']}: recorded {','.join(sorted(confirmed))}")
            changed += 1
    print(f"\nBackfilled {changed} user(s); {skipped} had gaps left alone.")


def cmd_reopen_service(args, settings: Settings, db: MigrationDB,
                       auth: AuthManager):
    """Clear a service from services_done so the next migrate genuinely
    reattempts it -- the gap reconcile_service_markers deliberately leaves
    alone.

    That function only reopens a service with zero items AND at least one
    FAILURE, on purpose: zero items alone is the ordinary shape of a user
    with nothing to migrate, and clearing that would re-walk every empty
    mailbox forever. But zero items and zero failures is also exactly what
    a delta's --days filter produces against a mailbox that has plenty of
    mail, just none inside the window -- indistinguishable from "empty" by
    the ledger alone, and reconcile_service_markers will never touch it.
    This is the operator saying "no, that one really has more."
    """
    rows = [r for r in db.all_identities() if r["entity_type"] == "user"]
    if args.user:
        want = {u.lower() for u in args.user}
        rows = [r for r in rows if r["source_email"] in want]
    elif not args.all_users:
        sys.exit("pass --user <source_email> (repeatable) or --all-users")
    services = set(args.services)
    changed = 0
    for r in rows:
        done = db.services_done(r["source_email"])
        keep = done - services
        if keep == done:
            continue
        db.set_services_done(r["source_email"], keep)
        changed += 1
    print(f"reopened {','.join(sorted(services))} for {changed} of "
          f"{len(rows)} user(s)")


def cmd_coverage(args, settings: Settings, db: MigrationDB, auth: AuthManager):
    """Which supported data types does the source actually contain?

    `scope` says what the engine can migrate; this says which of those the
    source has instances of. A supported category with zero instances is a
    path the migration will report success on without ever running.
    """
    import coverage_audit

    users = args.user or [r["source_email"] for r in db.all_identities()
                          if r["entity_type"] == "user"]
    if not users:
        print("no users in identity_map — run init-db first")
        return 2
    totals = coverage_audit.collect(auth, settings, users)
    rows = coverage_audit.assess(totals)
    if args.format == "json":
        import json as _json
        print(_json.dumps({"rows": rows, "totals": totals}, indent=2, default=str))
    else:
        print(coverage_audit.render(rows, totals))
    absent = [r for r in rows if r["verdict"] == coverage_audit.ABSENT]
    return 1 if (absent and not args.allow_absent) else 0


def cmd_scope(args, settings: Settings, db: MigrationDB, auth: AuthManager):
    """Print the migration scope manifest — what moves and what does not."""
    import scope as scope_mod

    if args.format == "json":
        print(scope_mod.as_json())
        return
    if args.format == "markdown":
        md = scope_mod.as_markdown()
        if args.out:
            with open(args.out, "w", encoding="utf-8") as fh:
                fh.write(md)
            print(f"Wrote {args.out}")
        else:
            print(md)
        return

    services = args.service or None
    statuses = args.status or None
    tally = scope_mod.counts()

    print("MIGRATION SCOPE")
    print("  [+] FULL     high fidelity")
    print("  [~] PARTIAL  migrated with a named fidelity loss")
    print("  [-] NONE     not migrated by this engine\n")
    print(f"  {'service':<10}{'full':>6}{'partial':>9}{'none':>7}")
    for svc in scope_mod.SERVICES:
        t = tally.get(svc, {})
        print(f"  {svc:<10}{t.get('FULL',0):>6}{t.get('PARTIAL',0):>9}"
              f"{t.get('NONE',0):>7}")

    for line in scope_mod.as_text(services, statuses):
        print(line)

    vol = scope_mod.planned_volume(db)
    print("\n== DISCOVERED VOLUME " + "=" * 78)
    if vol["users"]:
        print(f"  Users scanned : {vol['users']}")
        print(f"  Files         : {vol['files']:,} "
              f"({vol['native']:,} native Google docs)")
        print(f"  Folders       : {vol['folders']:,}  (max depth {vol['max_depth']})")
        print(f"  Messages      : {vol['messages']:,}")
        print(f"  Total bytes   : {vol['bytes'] / 1024**4:.3f} TB")
    else:
        print("  No discovery data yet — run 'python main.py discover'.")

    print("\n== OAUTH SCOPES REQUIRED " + "=" * 74)
    # Reported for THIS configuration, not the baseline: server_side mode and
    # the optional passes each widen the grant, and pasting the wrong list
    # into the Admin Console fails every call with unauthorized_client.
    baseline = scope_mod.oauth_scopes()
    effective = scope_mod.oauth_scopes(settings)
    for tenant, scopes in effective.items():
        print(f"\n  {tenant.upper()} tenant service account "
              f"(paste as one comma-separated line in Admin Console):")
        for s in scopes:
            extra = "" if s in baseline[tenant] else "   <- added by your config"
            print(f"    {s}{extra}")

    widened = {t: set(effective[t]) - set(baseline[t]) for t in effective}
    if any(widened.values()):
        print("\n  NOTE: your current settings widen the default grant. The "
              "options responsible:")
        if settings.transfer_mode in ("server_side", "move"):
            print(f"    TRANSFER_MODE={settings.transfer_mode:<15} -> source needs write "
                  "'drive' instead of 'drive.readonly'")
        if settings.migrate_calendar_acls:
            print("    MIGRATE_CALENDAR_ACLS=true     -> source needs write "
                  "'calendar' (acl.list rejects calendar.readonly)")
        if settings.migrate_gmail_settings:
            print("    MIGRATE_GMAIL_SETTINGS=true    -> both tenants need "
                  "'gmail.settings.basic'")


def cmd_ui(args, settings: Settings, db: MigrationDB, auth: AuthManager):
    """Launch the curses dashboard."""
    import tui
    db.close()
    sys.exit(tui.main(["--db", settings.db_path, "--refresh", str(args.refresh)]))


def _print_licence_shortfall(results: list[dict]) -> None:
    """Say out loud, at the end, that the target ran out of licences.

    A BLOCKED user is one the target cannot receive at all -- no account,
    or an account with no licence -- and is not a failure of this run:
    everything reachable still migrated. But buried in a per-user list 300
    lines long, that distinction is invisible. Live, a tenant exactly 100
    licences short finished a ten-hour migration whose only trace of the
    cause was a single warning line near the top of the log, and the
    headline number people actually read said "165 failed".

    Counted from BLOCKED rather than from the provisioning step, so it also
    covers an account that exists but holds no licence -- which is a
    different Google error, reported the same way, and was one of the 100.
    """
    blocked = [r for r in results if r.get("status") == "BLOCKED"]
    if not blocked:
        return
    domain = next((r["target"].split("@")[-1] for r in blocked
                   if "@" in (r.get("target") or "")), "")
    where = f" on {domain}" if domain else ""
    names = sorted(r["source"] for r in blocked)

    print("\n=== Licences needed ===")
    print(f"  {len(blocked)} user(s) did not migrate: "
          f"{domain or 'the target'} has no account, or no licence, for "
          f"them.")
    print("  This is not a failure of the run -- every user the target "
          "could receive has been migrated.")
    print(f"  Add {len(blocked)} licence(s){where} (through your reseller "
          "if the tenant is reseller-managed), then re-run: BLOCKED users "
          "are picked up")
    print("  automatically, and nothing already migrated is touched again.")
    print(f"  Affected: {', '.join(names[:5])}"
          + (f", +{len(names) - 5} more" if len(names) > 5 else ""))


def _productive_total(counters) -> int:
    """How many items a service actually MOVED.

    Every counter a service reports is work done except the ones that name
    work not done, so those two suffixes are the whole rule -- a new counter
    is counted without anyone remembering to add it here.
    """
    if not isinstance(counters, dict):
        return 0
    return sum(
        v for k, v in counters.items()
        if isinstance(v, (int, float))
        and not k.endswith("failed") and not k.endswith("skipped")
    )


def warn_services_that_moved_nothing(results: list[dict],
                                     services) -> list[str]:
    """Name every requested service that migrated nothing at all.

    A delta run asked for all six services against 265 users and inserted
    ZERO mail -- `--days` filters on message date, so a mailbox with no
    recent traffic yields nothing -- and the batch summary reported the run
    as a success, because every individual user had indeed succeeded. The
    per-user view cannot show this: it is only visible once the whole run is
    added up. Returns the names so a caller can test it without parsing
    stdout.
    """
    if not results or not services:
        return []
    silent = []
    for svc in sorted(services):
        moved = sum(_productive_total((r.get("services") or {}).get(svc))
                    for r in results)
        if moved == 0:
            silent.append(svc)
    if silent:
        print("\n=== Services that migrated NOTHING ===")
        for svc in silent:
            # One result per user per pass (an ordered run has three): count the people, not the rows (lesson 115).
            people = len({(r.get("source") or id(r)) for r in results})
            print(f"  {svc}: 0 items across {people} user(s)")
        print("  These were asked for and moved nothing. On a delta run the"
              "\n  usual cause is --days: it filters on the item's own date,"
              "\n  not on when it was last migrated.")
    return silent


def _print_batch_summary(results: list[dict], services=None) -> None:
    print("\n=== Batch summary ===")
    for r in sorted(results, key=lambda x: x["source"]):
        print(f"  {r['source']:<38}{r.get('status', '?'):<14}"
              f"{r.get('elapsed_sec', 0):>8.1f}s")
        for svc, st in (r.get("services") or {}).items():
            print(f"      {svc}: {st}")

    warn_services_that_moved_nothing(results, services)
    _print_licence_shortfall(results)

    # Latency and throughput, from the run that just happened. Printed
    # unconditionally because it is the first thing anyone asks when a
    # migration is slower than expected, and reproducing a six-hour run to
    # collect it is not an option.
    from metrics import METRICS

    print("\n=== API timing ===")
    print(METRICS.report())


# ======================================================================
# CLI
# ======================================================================
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="migrate",
        description="Tenant-to-tenant Google Workspace migration engine.",
    )
    p.add_argument("--db", help="override migration.db path")
    p.add_argument("--dry-run", action="store_true",
                   help="log every intended write without performing it")
    p.add_argument("--workers", type=int, help="override concurrent user count")
    # Internal: set by api_server.py when a request came from a signed-in
    # SaaS account, never by a human. Makes Settings() resolve that
    # account's own domains/keys/db_path from tenant_configs instead of
    # env.sh -- see config.py's Settings._load_account_tenant_config --
    # and doubles as the marker api_server.py's status polling greps
    # `ps -eo args=` for, so two accounts' concurrent runs never look like
    # the same process to it.
    p.add_argument("--account-id", type=int, default=None, help=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init-db", help="create schema and load identity_map")
    s.add_argument("--identities", help="CSV: source_email,target_email")
    s.add_argument("--force", action="store_true",
                   help="load the CSV even when its domains do not match "
                        "SOURCE_DOMAIN/TARGET_DOMAIN")
    s.add_argument("--auto-map", action="store_true",
                   help="derive mappings by matching localparts across tenants")
    s.add_argument("--include-missing", action="store_true",
                   help="with --auto-map, also map source users that have NO "
                        "target account yet, so provision-users can create "
                        "them. Without this a fresh target maps almost "
                        "nothing: auto-map only pairs accounts that already "
                        "exist, and provision-users only creates accounts "
                        "already mapped, so neither can start the other. "
                        "Every account created consumes a licence.")
    s.add_argument("--target-prefix", default="",
                   help="with --auto-map, map source X@src to <prefix>X@target "
                        "(e.g. d-: ward2@dharan.gov.np -> d-ward2@a.sarafgloabalexim.com)")
    s.set_defaults(func=cmd_init_db)

    s = sub.add_parser("preflight", help="verify DWD for every mapped user")
    s.set_defaults(func=cmd_preflight)

    s = sub.add_parser("repair",
                       help="survey the failure families a run left behind "
                            "and fix the fixable ones")
    s.add_argument("--apply", action="store_true",
                   help="mark resolvable failures resolved (default: report "
                        "only)")
    s.set_defaults(func=cmd_repair)

    s = sub.add_parser("verify-ledger",
                       help="check that mapped target items still exist "
                            "(a deleted account leaves the ledger claiming "
                            "work that is gone)")
    s.add_argument("--reopen", action="store_true",
                   help="forget mappings that no longer resolve, so the next "
                        "migrate run copies them again")
    s.add_argument("--spot-check", action="store_true",
                   help="also sample one real file per user (a few extra API "
                        "calls each; catches contents removed from an account "
                        "that itself survived)")
    s.set_defaults(func=cmd_verify_ledger)

    s = sub.add_parser("provision-users",
                       help="create mapped target users with source profiles and reconcile existing profiles")
    s.add_argument("--tenant", choices=["source", "target"], required=True)
    s.add_argument("--dry-run", action="store_true",
                   help="report what would be created, create nothing")
    s.add_argument("--yes", action="store_true",
                   help="skip the interactive domain confirmation "
                        "(for non-interactive callers like the web UI)")
    s.add_argument("--launcher-admitted", action="store_true", help=argparse.SUPPRESS)
    s.set_defaults(func=cmd_provision_users)

    s = sub.add_parser("discover", help="read-only pre-migration scan")
    s.add_argument("--user", action="append", help="limit to specific user(s)")
    s.add_argument("--include-mail", action="store_true")
    s.set_defaults(func=cmd_discover)

    s = sub.add_parser("migrate", help="run the full bulk copy")
    s.add_argument("--services", default="all",
                   help="drive,gmail,calendar,chat,contacts,tasks,keep — or 'all' "
                        "(the default: everything the tenant has). "
                        "for every per-user service. Shared Drives are not a "
                        "per-user service; run shared_drives.py, or use "
                        "phases.py which sequences both.")
    s.add_argument("--user", action="append", help="limit to specific user(s)")
    s.add_argument("--verify-after", action="store_true",
                   help="when the run ends, compare every user it touched with the "
                        "target one to one (verify_sample.py) and save the evidence "
                        "under logs/quick/. Read-only; how a quick migration checks "
                        "itself with nobody watching.")
    s.add_argument("--ordered", action="store_true",
                   help="run the services as separate passes across ALL users -- "
                        "Drive, then mail, then the rest -- instead of "
                        "interleaved per user. Needed for Drive links in mail "
                        "to resolve to files another user owns.")
    s.set_defaults(func=cmd_migrate)

    s = sub.add_parser("delta", help="incremental catch-up pass")
    s.add_argument("--services", default="all")
    s.add_argument("--days", type=int, default=2,
                   help="look-back window for Gmail/Calendar delta queries")
    s.add_argument("--user", action="append")
    s.add_argument("--ordered", action="store_true",
                   help="as migrate: Drive for every user first, then mail, so a new mail's link to another "
                        "user's new file resolves in this same run")
    s.set_defaults(func=cmd_delta)

    s = sub.add_parser("run-shard", help=argparse.SUPPRESS)
    s.add_argument("--services", required=True)
    s.add_argument("--results", required=True)
    s.add_argument("--delta", action="store_true")
    s.add_argument("--days", type=int, default=0)
    s.add_argument("--user", action="append")
    s.set_defaults(func=cmd_run_shard)

    s = sub.add_parser("syncacls", help="recreate per-file ACLs on migrated items")
    s.add_argument("--user", action="append")
    s.set_defaults(func=cmd_syncacls)

    s = sub.add_parser("mirror",
                       help="one mirror cycle: carry every source change since the last one "
                            "onto the same target items (mirror.py)")
    s.add_argument("--decide", choices=["apply", "keep"],
                   help="answer held deletions instead of running a cycle")
    s.set_defaults(func=cmd_mirror)

    s = sub.add_parser("restore-direct-grants",
                       help="put back a direct grant a file held on top of an inherited one")
    s.add_argument("--user", action="append")
    s.set_defaults(func=cmd_restore_direct_grants)

    s = sub.add_parser("tally",
                       help="count both tenants and spot-check a sample "
                            "(read-only; feeds the run report's fidelity)")
    s.add_argument("--user", action="append", help="limit to specific user(s)")
    s.add_argument("--sample-users", type=int, default=5,
                   help="users to spot-check for checksums, timestamps and "
                        "sharing (heavy; 0 skips it)")
    s.add_argument("--samples", type=int, default=25,
                   help="files checksummed per sampled user")
    s.add_argument("--counts-only", action="store_true",
                   help="count only; skip the spot-checks")
    s.set_defaults(func=cmd_tally)

    s = sub.add_parser("status",
                       help="is anything running, how far, is memory coping")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("report", help="print migration status and failures")
    s.add_argument("--max-failures", type=int, default=20)
    s.set_defaults(func=cmd_report)

    s = sub.add_parser("backfill-services",
                       help="record which services an older ledger completed")
    s.add_argument("--services", required=True,
                   type=lambda v: [x.strip() for x in v.split(",") if x.strip()],
                   help="comma-separated, e.g. drive")
    s.set_defaults(func=cmd_backfill_services)

    s = sub.add_parser("reopen-service",
                       help="undo a service's completion marker so the "
                            "next migrate genuinely reattempts it")
    s.add_argument("--services", required=True,
                   type=lambda v: [x.strip() for x in v.split(",") if x.strip()],
                   help="comma-separated, e.g. gmail")
    s.add_argument("--user", action="append",
                   help="limit to specific source user(s); repeatable")
    s.add_argument("--all-users", action="store_true",
                   help="apply to every user -- required if --user is omitted")
    s.set_defaults(func=cmd_reopen_service)

    s = sub.add_parser("coverage",
                       help="which supported data types the source actually has")
    s.add_argument("--user", action="append", help="limit to specific source user(s)")
    s.add_argument("--format", default="text", choices=["text", "json"])
    s.add_argument("--allow-absent", action="store_true",
                   help="report gaps but still exit 0")
    s.set_defaults(func=cmd_coverage)

    s = sub.add_parser("scope", help="print exactly what will and will not migrate")
    s.add_argument("--service", action="append",
                   choices=["drive", "gmail", "calendar", "identity", "other"])
    s.add_argument("--status", action="append",
                   choices=["FULL", "PARTIAL", "NONE"],
                   help="e.g. --status NONE to review only what is left behind")
    s.add_argument("--format", default="text",
                   choices=["text", "markdown", "json"])
    s.add_argument("--out", help="write to a file instead of stdout")
    s.set_defaults(func=cmd_scope)

    s = sub.add_parser("ui", help="launch the terminal dashboard")
    s.add_argument("--refresh", type=float, default=2.0)
    s.set_defaults(func=cmd_ui)

    return p


def _claim_ledger(settings) -> None:
    """A ledger serves one source -> target pair. Built for another, it is archived and a
    fresh one started before anything reads it (db.claim_for_pair) -- and that account's
    mirror is switched off, since it follows the old pair's users."""
    import re
    import db as ledger
    try:
        # An account's ledger read without its account sees the default pair and was archived (account 11,
        # 12 Dec 2026: MIGRATION_DB set, --account-id left out; put back by hand).
        if getattr(settings, "account_id", None) is None and re.search(r"[/\\]accounts[/\\]\d+[/\\]", str(settings.db_path)):
            raise ValueError(f"{settings.db_path} is an account's ledger: run with --account-id")
        if getattr(settings, "account_id", None) is not None and not hasattr(settings, "_follow_ledger_pair"):
            import control_plane_db as cpdb
            import sqlite3
            with cpdb.ro() as c:
                exists = c.execute("SELECT 1 FROM sqlite_master WHERE name='tenant_follow_bindings' AND type='table'").fetchone()
                pinned = c.execute("SELECT ledger_source,ledger_target FROM tenant_follow_bindings WHERE account_id=? AND side='source'",
                    (settings.account_id,)).fetchone() if exists else None
            if pinned:
                expected = (pinned[0], pinned[1])
                with sqlite3.connect(f"file:{settings.db_path}?mode=ro", uri=True) as c:
                    current = ledger._ledger_pair_of(c)
                if current != expected or (settings.source_domain, settings.target_domain) != expected:
                    raise ValueError("This ledger has pinned tenant identities. Use the verified handover workflow; changing domain strings must not archive its mappings.")
        pair = getattr(settings, "_follow_ledger_pair", (settings.source_domain, settings.target_domain))
        archived = ledger.claim_for_pair(settings.db_path, *pair)
    except Exception as exc:      # noqa: BLE001 - a ledger we cannot judge is refused, not guessed at
        print(f"LEDGER CHECK FAILED: {exc}", flush=True)
        raise SystemExit(2)
    if not archived:
        return
    print(f"LEDGER ARCHIVED: it belonged to another pair; kept as {archived}. This run "
          f"starts a fresh ledger for {settings.source_domain} -> {settings.target_domain}.",
          flush=True)
    aid = getattr(settings, "account_id", None)
    if aid is not None:
        try:
            import control_plane_db as cpdb
            with cpdb.rw() as c:
                c.execute("UPDATE mirror_settings SET enabled=0 WHERE account_id=?", (aid,))
        except Exception as exc:      # noqa: BLE001 - the archive stands without it
            log.warning("could not switch the old pair's mirror off: %s", exc)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    settings = Settings(account_id=args.account_id)
    # The run's own target, for code that reads it from the environment: failpoints.hit judges "is the target a
    # declared sandbox" from TARGET_DOMAIN, which an API-launched run (domains from the account) never set -- every
    # campaign failpoint was ignored as "target '' is not a declared sandbox" (fp2-live, 24 Nov 2026). Shards inherit it.
    if settings.target_domain and not os.environ.get("TARGET_DOMAIN"):
        os.environ["TARGET_DOMAIN"] = settings.target_domain
    if args.db:
        settings.db_path = args.db
    if args.dry_run:
        settings.dry_run = True
    if args.workers:
        settings.user_workers = args.workers
        # Mirrored into the env var _auto()'s own default_factory checks, so
        # it is the one signal run_batch's per-pass re-probe also respects --
        # an operator who typed --workers has decided, same as one who set
        # USER_WORKERS directly.
        os.environ["USER_WORKERS"] = str(args.workers)

    setup_logging(settings)
    _install_signal_handlers()
    os.makedirs(settings.scratch_dir, exist_ok=True)

    if settings.dry_run:
        log.warning("DRY RUN — no writes will be made to %s",
                    settings.target_domain)

    if args.command == "mirror" and not args.decide:
        import background_delta as bg
        cfg = bg.config(settings.account_id)
        if cfg.get("background"):
            bg.install(settings)
        if cfg.get("follow_domains"):
            try:
                import tenant_follow
                tenant_follow.prepare(settings, cfg["recovery_admins"])
            except bg.Deferred as exc:
                bg.state(settings.account_id, "WAITING", str(exc))
                return STOPPED_RC
            except Exception as exc:
                bg.state(settings.account_id, "BLOCKED", str(exc))
                log.error("Domain-following delta refused before opening its ledger: %s", exc)
                return 2
    _claim_ledger(settings)
    db = MigrationDB(settings.db_path)
    if hasattr(settings, "_follow_subjects"):
        from tenant_follow import FollowingLedger
        db = FollowingLedger(db, settings._follow_subjects)
    auth = AuthManager(settings)

    try:
        args.func(args, settings, db, auth)
    finally:
        db.close()
    # A run that Stop ended did not finish. Exiting 0 told the API to start its
    # follow-ons -- repair, then a tally whose auto-fix re-launched the very user just
    # stopped (live: 10 minutes after Stop). 130 is the shell's code for an interrupt.
    return STOPPED_RC if SHUTDOWN.is_set() else 0


STOPPED_RC = 130


if __name__ == "__main__":
    import job_exit
    job_exit.run(main)      # the exit is known even if the API that started this restarted
