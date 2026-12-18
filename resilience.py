"""
resilience.py
=============
Retry/backoff, rate limiting, and the persisted daily upload quota guard.

403 is not one error
---------------------
`rateLimitExceeded`, `userRateLimitExceeded` and `quotaExceeded` are transient
and must be retried. `insufficientPermissions`, `storageQuotaExceeded`,
`cannotDownloadFile`, `domainPolicy`, and any reason we don't recognise are
permanent — retrying them burns quota and hides real bugs behind a wall of log
noise. We branch on the `reason` field inside the error body, not the HTTP
status code, because the status code alone (403) cannot tell these apart.

Full jitter, not partial
------------------------
Delay is `random.uniform(0, base * 2**n)`. When many threads collide on the
same quota bucket, partial jitter (e.g. `base/2 + random.uniform(0, base/2)`)
leaves them synchronised enough to re-collide on the next attempt.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import random
import re
import sys
import threading
import time
from collections import deque
from typing import Callable, TypeVar

import http.client
import socket
import ssl

from googleapiclient.errors import HttpError

# Imported as a module, not `from metrics import METRICS`. A by-value
# binding means a test (or anything else) that swaps the collector has to
# patch this module's global as well as metrics' own -- and the next
# module to import it silently measures into the old collector if anyone
# forgets. One indirection removes a whole class of that.
import metrics

# Transient failures that are not HttpError. Every one of these was observed
# permanently failing an item on a multi-hour run, because the retry decorator
# only ever caught HttpError.
#
# google.auth is imported defensively: it is a hard dependency of the client,
# but this module must not fail to import if that ever changes.
try:  # pragma: no cover - exercised implicitly by every real run
    from google.auth.exceptions import TransportError as _GoogleTransportError

    _AUTH_ERRORS: tuple[type[BaseException], ...] = (_GoogleTransportError,)
except Exception:  # noqa: BLE001
    _AUTH_ERRORS = ()

try:  # pragma: no cover
    # httplib2 raises its own DNS failure, not a socket.gaierror: P3.7 run 14 (22 Nov 2026) failed 55 Drive items in
    # a two-minute DNS drop, each in 0.1 s, past the network-down ride-out below.
    from httplib2 import ServerNotFoundError as _Httplib2ServerNotFound

    _AUTH_ERRORS += (_Httplib2ServerNotFound,)
except Exception:  # noqa: BLE001
    pass

TRANSPORT_ERRORS: tuple[type[BaseException], ...] = (
    ConnectionError,          # covers ConnectionReset/Aborted/Refused, BrokenPipe
    socket.timeout,
    socket.gaierror,          # DNS blips resolve as a failed item otherwise
    ssl.SSLError,
    http.client.IncompleteRead,
    http.client.BadStatusLine,
    http.client.ResponseNotReady,
) + _AUTH_ERRORS

log = logging.getLogger(__name__)

T = TypeVar("T")


class PermanentAPIError(Exception):
    """Raised for errors retrying will never fix. Callers should give up."""


class RetryBudgetExceeded(RuntimeError):
    """Retries (or the elapsed budget) spent on a transient Google failure. A RuntimeError, so every
    existing `except RuntimeError` still catches it; the fields say which status it was, how many
    attempts it took and how long, so a caller can tell "Google was down" from "this is wrong"."""

    def __init__(self, message: str, status: int | None = None, attempts: int = 0, elapsed: float = 0.0):
        super().__init__(message)
        self.status, self.attempts, self.elapsed = status, attempts, elapsed


NETWORK_DOWN_BUDGET_SEC = float(os.getenv("NETWORK_DOWN_BUDGET_SEC", "600"))
NETWORK_DOWN_SIGNS = ("unable to find the server", "name or service not known", "temporary failure in name resolution",
                      "nodename nor servname", "network is unreachable", "no route to host", "getaddrinfo failed")


def network_down(exc: BaseException) -> bool:
    """The box cannot reach the internet at all (DNS or routing), as opposed to one slow or reset request."""
    if isinstance(exc, socket.gaierror):
        return True
    text = f"{exc} {getattr(exc, '__cause__', '') or ''}".lower()
    return any(sign in text for sign in NETWORK_DOWN_SIGNS)


class TransportExhausted(RuntimeError):
    """
    The connection failed repeatedly and we stopped trying.

    Distinct from a plain RuntimeError because the *uncertainty* differs. An
    API that returned 500 five times told us five times that it did not do the
    thing. A socket that reset mid-write told us nothing: the write may have
    landed and only the response was lost. Anything whose duplicate a user
    would see -- a second copy of an email, most obviously -- needs to check
    before assuming it can simply try again.

    Subclasses RuntimeError so every existing handler keeps working unchanged.
    """


class QuotaExhausted(Exception):
    """Raised when a reservation would exceed the daily per-user upload cap."""


# ======================================================================
# Retry / backoff
# ======================================================================
# sharingRateLimitExceeded too (GAM retries it; Bitport read it as permanent and failed the grant on its first refusal,
# while counting it as pacing). Drive's own daily sharing ceiling exhausts the ladder and is owed to the repair as before.
TRANSIENT_403_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded", "sharingRateLimitExceeded"}
RETRYABLE_STATUSES = {429, 500, 502, 503, 504}

# A 400 is permanent by default, and that is right: a malformed request does
# not improve on retry. This one is the exception, and it is the same
# freshly-created-account lag already documented below for 401 impersonation
# -- Drive's sharing check does not see a new Workspace account for some
# minutes after the Directory API reports it created.
#
# Measured on a from-scratch run into a tenant provisioned two hours earlier:
# 134 grants refused this way, every one naming an account that existed. As
# a permanent 400 they were never retried, so each became a failed grant that
# the post-run repair had to verify against the directory and resolve -- work
# that only exists because the original call gave up immediately.
#
# Matched on the stable fragment: Drive writes "no Google accountS ... these
# email addressES" for several grantees and "no Google account ... this email
# address" for one.
TRANSIENT_400_FRAGMENTS = ("no google account",)
# ...but only one retry. It covers a colleague whose account was created moments ago;
# one with no account at all never clears, and the full ladder (~40 s a grant) left a
# live run copying nothing for 30 minutes. A grant still refused after the second try
# is recorded as owed (drive_engine) and granted by repair once the account exists.
NO_ACCOUNT_RETRY_BUDGET = 1

# Gmail answers a read 400 failedPrecondition ("Precondition check failed") while the mailbox is busy -- live, an
# rfc822msgid search on c10 while Google's DMS import wrote into it (a. -> b. P3.5 run 2, 20 Nov 2026); the same
# search a minute later answered. A mailbox with Gmail switched off answers it every time, so a few tries, not the
# full ladder.
GMAIL_PRECONDITION_RETRY_BUDGET = 3
# Drive answers a new upload (files.create on /upload/) with 409 "conflict" now and then, with no file left behind
# (judy@a., P3.7 run 1, 21 Nov 2026: the cascade fell back to a Docs API rebuild that drops images). Retried twice,
# create uploads only; an update's 409 is a real conflict and stays permanent.
DRIVE_UPLOAD_CONFLICT_RETRY_BUDGET = 2


def _is_drive_upload_conflict(status, reason, exc) -> bool:
    text = str(exc)
    return status == 409 and reason == "conflict" and "/upload/drive/v3/files?" in text


def _is_gmail_precondition(status: int, reason: str, exc) -> bool:
    return status == 400 and reason == "failedPrecondition" and "gmail.googleapis.com" in str(exc)

# A 403 insufficientPermissions is permanent by default and usually should
# be: it is how Drive says a user may not touch a file, and retrying that
# six times per file wastes the quota real work needs.
#
# Google sends TWO different things under that one reason, and only one of
# them is a denial:
#
#   "The user does not have sufficient permissions for this file"
#       -- a real denial. Permanent, unchanged.
#   "Request had insufficient authentication scopes"
#       -- the TOKEN, not the file. Seen intermittently on a run whose
#          scope_guard reported every required scope authorised on both
#          tenants, and on files whose owner could export them perfectly
#          when the same call was repeated by hand minutes later. It tracks
#          the credential refreshes visible in the same logs.
#
# 87 files were lost to the second kind on one run -- every copy strategy
# "failed", none retried, no mapping written. The blast radius of being
# wrong here is bounded: a genuinely missing scope still fails after the
# retries, and scope_guard refuses the run before it starts.
TRANSIENT_403_MESSAGES = ("insufficient authentication scopes",)

# Attempts allowed for the token-scope 403 specifically. Beyond the standard
# ladder every wait is max_delay, so 11 attempts is roughly six minutes of
# patience against the one transient here that outlives a normal backoff.
SCOPE_RETRY_BUDGET = 11

# Attempts for a rate-limit 403, which is the server asking for time rather
# than refusing. Nine lands at roughly three minutes with the ladder capped
# at max_delay -- long enough to outlast a per-project quota window, short
# enough that a genuinely stuck call still fails the item rather than the
# run. Retry-After is honoured ahead of the ladder whenever Google sends it.
RATE_LIMIT_RETRY_BUDGET = 9

# A freshly created Workspace account is not always immediately ready to be
# impersonated over domain-wide delegation -- confirmed live on
# seeduser382@source.rohitrokaya.com.np, created by create_until_full
# moments earlier, which failed its very first Drive call this way despite
# already being created with changePasswordAtNextLogin=False (the *other*,
# permanent cause of this exact message -- see provision.py's docstring).
# A 401 is normally treated as permanent (a bad/expired credential retrying
# will never fix), so this carve-out is narrowed to that one literal message
# rather than retrying every 401 -- an actually-revoked or never-delegated
# credential returns the same string and simply exhausts max_retries instead
# of hanging forever, surfacing as a failure the same as it always did.
_ACTIVE_SESSION_INVALID = "active session is invalid"


def _is_transient_401(reason: str, exc: HttpError) -> bool:
    return reason == "authError" and _ACTIVE_SESSION_INVALID in str(exc).lower()


def _extract_reason(exc: HttpError) -> str:
    try:
        content = exc.content
        if isinstance(content, bytes):
            content = content.decode("utf-8", errors="replace")
        body = json.loads(content)
        errors = (body.get("error") or {}).get("errors") or []
        if errors and errors[0].get("reason"):
            return errors[0]["reason"]
        return (body.get("error") or {}).get("status", "") or ""
    except Exception:  # noqa: BLE001 - malformed error bodies happen
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return ""


# -- which Google limit refused a call -------------------------------------------
# The reason alone does not say whose limit it was: Drive answers "rateLimitExceeded"
# for more than one of its limits, and only the message names the one that bound
# ("... limit 'Write requests per minute per user' ..."). That decides whether a second
# Cloud project could help, so every pacing refusal is counted by reason AND by what
# Google said, the first of each kind logged in full and a running tally once a minute.
PACING_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded",
                  "sharingRateLimitExceeded"}
REJECTIONS: dict = {}
_REJ_LOCK = threading.Lock()
_rej_tally_at = [0.0]
REJECTION_TALLY_SEC = 60


def _google_said(exc: HttpError) -> str:
    """The limit Google named, else its message and error domain."""
    try:
        content = exc.content.decode("utf-8", "replace") if isinstance(exc.content, bytes) else exc.content
        err = json.loads(content).get("error") or {}
        msg = err.get("message") or ""
        domain = ((err.get("errors") or [{}])[0] or {}).get("domain") or ""
    except Exception:  # noqa: BLE001 - malformed error bodies happen
        msg, domain = str(exc), ""
    named = re.search(r"limit '([^']+)'", msg)
    said = named.group(1) if named else msg.strip()[:120]
    return f"{said} [{domain}]" if domain else said


def note_pacing_refusal(label: str | None, status: int, reason: str, exc: HttpError) -> None:
    key = (label or "api", status, reason or "?", _google_said(exc))
    now = time.monotonic()
    with _REJ_LOCK:
        first = key not in REJECTIONS
        REJECTIONS[key] = REJECTIONS.get(key, 0) + 1
        tally = now - _rej_tally_at[0] >= REJECTION_TALLY_SEC
        if tally:
            _rej_tally_at[0] = now
            snapshot = sorted(REJECTIONS.items(), key=lambda kv: -kv[1])
    if first:
        log.warning("Google refused %s: HTTP %s %s -- %s", *key)
    if tally:
        log.info("Google pacing refusals so far: %s", "; ".join(
            f"{n} x {lbl} HTTP {st} {rsn} ({said})" for (lbl, st, rsn, said), n in snapshot))


def _status_of(exc: HttpError) -> int:
    try:
        return int(exc.resp.status)
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return 0


def _service_disabled_hint(exc: Exception, reason: str) -> str:
    """Turn Google's SERVICE_DISABLED wall of text into the one line that fixes it.

    Google's own message is technically complete and practically useless: it
    quotes a project *number* ("project 881431668245"), which nobody
    recognises, buries the API name in a URL, and says nothing about the
    distinction that actually matters here -- that this is API enablement in
    the Cloud console, NOT a domain-wide delegation scope. That confusion cost
    this project a full seeding run: DWD showed 17/17 scopes live on the
    source while People and Tasks were never enabled on the project, so
    contacts and tasks produced nothing and the run reported success.

    Best-effort and additive: if the shape of the error changes, the original
    message is still there in full.
    """
    if reason not in ("SERVICE_DISABLED", "accessNotConfigured"):
        return ""
    blob = str(exc)
    api = re.search(r"([a-z0-9-]+\.googleapis\.com)", blob)
    proj = re.search(r"projects?[/ =]([A-Za-z0-9-]+)", blob)
    api_name = api.group(1) if api else "the API"
    project = proj.group(1) if proj else "<project>"
    return (f"\n  This is Cloud API ENABLEMENT, not a DWD scope -- a granted "
            f"scope does not switch the API on.\n"
            f"  Fix:  gcloud services enable {api_name} --project={project}\n"
            f"  Then: python3 ensure_apis.py --tenant <source|target>  "
            f"(re-checks, and can enable when permitted)")


def _is_transient_400(exc: HttpError | None) -> bool:
    """Is this 400 the freshly-created-account lag rather than a bad request?"""
    if exc is None:
        return False
    blob = str(exc).lower()
    return any(f in blob for f in TRANSIENT_400_FRAGMENTS)


def _is_transient_403(exc: HttpError | None) -> bool:
    """Is this 403 about the token rather than about the file?"""
    if exc is None:
        return False
    blob = str(exc).lower()
    return any(f in blob for f in TRANSIENT_403_MESSAGES)


def _is_permanent(status: int, reason: str, exc: HttpError | None = None) -> bool:
    if status == 403:
        if _is_transient_403(exc):
            return False
        return reason not in TRANSIENT_403_REASONS
    if status == 401 and exc is not None and _is_transient_401(reason, exc):
        return False
    if status == 400 and (_is_transient_400(exc) or _is_gmail_precondition(status, reason, exc)):
        return False
    if _is_drive_upload_conflict(status, reason, exc):
        return False
    if status in RETRYABLE_STATUSES:
        return False
    return True


# Gmail's per-user limit says WHEN in the error body ("User-rate limit exceeded.  Retry after
# 2026-10-31T04:53:11.049Z"), 15-30 minutes ahead, and sends no Retry-After header. The ladder
# (~4 minutes) gave up long before it: live, 729 messages unverifiable and one user's whole mail
# pass FAILED (sandbox A/B, 2026-10-31). Waits longer than RETRY_AFTER_CAP_SEC still fail the item.
_RETRY_AFTER_AT = re.compile(r"Retry after (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z)")
RETRY_AFTER_CAP = float(os.getenv("RETRY_AFTER_CAP_SEC", "1800"))


def _retry_after_seconds(exc: HttpError) -> float | None:
    """Seconds Google asked us to wait: a Retry-After header, or a "Retry after <time>" in the body."""
    resp = getattr(exc, "resp", None)
    val = resp.get("retry-after") or resp.get("Retry-After") if resp is not None else None
    if val:
        try:
            return float(val)
        except (TypeError, ValueError):
            pass
    m = _RETRY_AFTER_AT.search(str(exc) + " " + str(getattr(exc, "content", b"")[:2000]))
    if not m:
        return None
    from datetime import datetime, timezone
    at = datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
    return max((at - datetime.now(timezone.utc)).total_seconds(), 1.0)


def _wait(delay: float) -> None:
    """time.sleep, but a long wait still hears Stop: a Retry-After can be half an hour."""
    end = time.monotonic() + delay
    while (left := end - time.monotonic()) > 0:
        main = sys.modules.get("main")
        if left > 5 and main is not None and getattr(main, "SHUTDOWN", None) is not None \
                and main.SHUTDOWN.is_set():
            raise RuntimeError("stopped while waiting out a Google rate limit")
        time.sleep(min(left, 5.0))


def _ask_hook(before_retry):
    """
    Run a before_retry hook without letting it become a new failure mode.

    The hook makes an API call, and it is invoked from inside an exception
    handler at the exact moment the network is known to be unwell -- which is
    the state that got us here. An unguarded call would let a second failure
    propagate out of the handler and kill the whole retry, and it would do so
    precisely when a copy of the work may already exist on the server: the
    case the hook was added to make safer.

    So a failing hook degrades to "we could not check", and the retry proceeds
    on the original terms. That accepts the duplicate risk rather than
    converting it into a certain hard failure, which is the trade this
    codebase makes everywhere else.
    """
    if before_retry is None:
        return None
    try:
        return before_retry()
    except Exception as exc:  # noqa: BLE001 - a hook must never fail the retry
        log.debug("before_retry hook failed, proceeding with the retry: %s", exc)
        return None


def shutdown_requested() -> bool:
    """True once main.py's SHUTDOWN flag has been set, by SIGINT/SIGTERM or
    the memory watchdog.

    migrate_user() already checks this BETWEEN services, but a service's own
    per-item loop (every space, every file, every event) does not -- so an
    operator's Stop only took effect once whatever service happened to be
    running had walked its entire list. Live, that meant a Stop against a
    user with a large Chat history sat unresponsive for minutes after two
    separate SIGINTs, because ChatMigrator.run() had no checkpoint of its
    own between spaces. Every engine's run() should call this inside its
    own per-item loop and break, not just rely on the coarser check above it.

    Imported lazily to avoid a resilience<->main circular import: main.py
    imports every engine, which imports resilience, at module load time --
    by the time any engine's run() actually executes, main has always
    finished importing, so this is a cheap sys.modules lookup, not a
    re-execution."""
    import main
    import background_delta
    background_delta.checkpoint()
    return main.SHUTDOWN.is_set()


def retry_on_google_error(
    max_retries: int = 6, base_delay: float = 1.0, max_delay: float = 60.0,
    before_retry: Callable[[], T | None] | None = None,
    label: str | None = None,
    on_quota_rejection: Callable[[str], None] | None = None,
    quota_reasons: frozenset | None = None,
    max_elapsed: float | None = None,
) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """
    Decorator: retry transient Google API failures with full-jitter exponential
    backoff; raise `PermanentAPIError` immediately for anything that will never
    succeed on retry; raise `RuntimeError` once retries are exhausted.

    before_retry
    ------------
    Called between a failure and the next attempt, but *only* when the failure
    left it genuinely unknown whether the call landed: a transport error, or a
    5xx. If it returns a non-None value, that value is returned instead of
    re-executing.

    This exists because the dangerous case for a non-idempotent write is not
    the one that raises. It is:

        attempt 1   lands server-side, response lost to a reset socket
        attempt 2   performs the write a SECOND time, returns 200
        decorator   reports success; nothing raises; nobody is any the wiser

    A guard wrapped around the decorator cannot see that -- it only runs when
    every attempt failed, which is precisely the case where the write most
    likely did *not* land. The check has to happen before each retry, which
    means it has to live in here.

    Not called for 429/rate-limit or 403 quota failures: those mean the
    request was rejected before it was processed, so there is nothing to
    adopt and a lookup would just spend quota confirming it.

    on_quota_rejection
    -------------------
    Called once per attempt Google rejected for pacing (rateLimitExceeded,
    userRateLimitExceeded, quotaExceeded) -- immediately, before the sleep -- with
    Google's reason, so whoever listens can say WHICH limit pushed back.
    `quota_reasons` narrows which of those it hears: a limiter modelling a
    whole PROJECT must not learn from userRateLimitExceeded, one account's own
    budget (see drive_engine.PROJECT_QUOTA_REASONS).

    max_elapsed
    -----------
    A wall-clock budget for one call, all attempts and waits together. None (every engine) keeps
    the ladders above exactly as they were. The verifier sets one: its ladder honours a Retry-After
    up to RETRY_AFTER_CAP (30 min) per attempt, so one Docs 503 could hold the single-threaded
    Drive loop for the better part of an hour. A wait that would end after the budget is not
    started: RetryBudgetExceeded is raised at once, so the caller can queue the item and go on.

    Without it, an AdaptiveRateLimiter only learns a project is overshot when a
    call's own retry ladder finally gives up (drive_engine.py penalises it then,
    around the whole call) -- as late as ~4 minutes after the FIRST rejection,
    and deaf to every one of the intervening ones. Live, a burst of many
    concurrent grants each ran their own ~4-minute ladder in ignorance of the
    others: 425 permanently failed before the limiter had cut the rate far
    enough, while the limiter's own "no pushback" reading (nothing had reached
    exhaustion yet) made it look like nothing was wrong. This callback lets the
    limiter hear the FIRST rejection instead of only the last, so concurrent
    siblings under the same project limiter see the reduced rate within
    seconds, not minutes.
    """

    def decorator(fn: Callable[..., T]) -> Callable[..., T]:
        @functools.wraps(fn)
        def wrapper(*args, **kwargs) -> T:
            attempt = 0
            call_started = time.monotonic()
            network_down_since = None
            while True:
                # Timed here because every Google call in the engine passes
                # through this decorator, so instrumenting it needs no change
                # at any call site -- and a call site that forgot to
                # instrument itself would silently skew the distribution the
                # concurrency work is going to be sized against.
                started = time.monotonic()
                try:
                    result = fn(*args, **kwargs)
                    metrics.METRICS.record(label or "api", time.monotonic() - started,
                                   ok=True, retried=attempt > 0)
                    return result
                except HttpError as exc:
                    metrics.METRICS.record(label or "api", time.monotonic() - started)
                    metrics.METRICS.refuse(label or "api")
                    status = _status_of(exc)
                    reason = _extract_reason(exc)
                    if status == 429 or reason in PACING_REASONS:
                        note_pacing_refusal(label, status, reason, exc)
                    if _is_permanent(status, reason, exc):
                        raise PermanentAPIError(
                            f"HTTP {status} ({reason or 'unknown reason'}): {exc}"
                            + _service_disabled_hint(exc, reason)
                        ) from exc

                    attempt += 1
                    # The token-scope 403 gets a longer budget than anything
                    # else, because it is the only transient here measured in
                    # MINUTES rather than seconds.
                    #
                    # The standard ladder is 1+2+4+8+16+32 -- about 63
                    # seconds. Live, that was not enough: 49 files failed
                    # "Request had insufficient authentication scopes" having
                    # exhausted all six attempts, on a tenant whose scopes
                    # were fully authorised, and the identical export
                    # succeeded by hand minutes later. Every one of the 49
                    # was a real, unrecoverable file loss -- none had a
                    # mapping afterwards.
                    #
                    # Extra attempts land at max_delay each, so this buys
                    # roughly six minutes instead of one. Deliberately scoped
                    # to this single message: a genuine permission denial is
                    # still permanent and never reaches here at all, and
                    # widening the budget for everything would spend minutes
                    # per file on errors that will never clear.
                    budget = max_retries
                    if status == 400 and _is_transient_400(exc):
                        budget = min(max_retries, NO_ACCOUNT_RETRY_BUDGET)
                    elif _is_gmail_precondition(status, reason, exc):
                        budget = min(max_retries, GMAIL_PRECONDITION_RETRY_BUDGET)
                    elif _is_drive_upload_conflict(status, reason, exc):
                        budget = min(max_retries, DRIVE_UPLOAD_CONFLICT_RETRY_BUDGET)
                    elif _is_transient_403(exc):
                        budget = max(max_retries, SCOPE_RETRY_BUDGET)
                    elif reason in TRANSIENT_403_REASONS or status == 429:
                        # A 429 is "slow down" whatever its reason: the Sheets per-minute read quota answers
                        # 429 RESOURCE_EXHAUSTED, which six tries (about a minute) did not outlast when every
                        # twin finished its Drive pass at once (P3.5 run 2, 20 Nov 2026: three link rewrites lost).
                        # A rate limit is transient BY DEFINITION -- it is
                        # the server saying "later", not "no". The standard
                        # ladder gives it about a minute, which is short
                        # against a per-project quota window: live, one
                        # calendar event exhausted all six attempts and was
                        # lost, on a run whose own profile showed zero
                        # threads in backoff, so nothing was queued behind
                        # it either.
                        #
                        # Narrower than the scope budget deliberately. This
                        # applies only to the three reasons Google uses for
                        # "slow down" -- the widening the comment above
                        # warns against is spending minutes on errors that
                        # will never clear, and these always clear.
                        budget = max(max_retries, RATE_LIMIT_RETRY_BUDGET)
                        # Every rejection, including the one that is about to exhaust the
                        # budget below -- a limiter told late is a limiter that told a whole
                        # burst of siblings nothing.
                        if on_quota_rejection is not None and (
                                quota_reasons is None or reason in quota_reasons):
                            on_quota_rejection(reason or "unknown")
                    if attempt > budget:
                        raise RetryBudgetExceeded(
                            f"exhausted {budget} retries on HTTP {status} "
                            f"({reason or 'unknown reason'}): {exc}",
                            status=status, attempts=attempt,
                            elapsed=time.monotonic() - call_started,
                        ) from exc

                    retry_after = _retry_after_seconds(exc)
                    if retry_after is not None and retry_after > RETRY_AFTER_CAP:
                        raise RuntimeError(
                            f"HTTP {status} ({reason or 'unknown reason'}): Google asked for "
                            f"{retry_after:.0f}s, over RETRY_AFTER_CAP_SEC: {exc}") from exc
                    if retry_after is not None:
                        # Google's own time, not the ladder's cap: retrying sooner is only refused
                        # again. A little jitter so every waiting thread does not return at once.
                        delay = retry_after + random.uniform(0, 1)
                    else:
                        delay = random.uniform(
                            0, min(max_delay, base_delay * (2 ** (attempt - 1)))
                        )
                    if max_elapsed is not None and (
                            time.monotonic() - call_started + delay > max_elapsed):
                        raise RetryBudgetExceeded(
                            f"HTTP {status} ({reason or 'unknown reason'}): the next wait ({delay:.0f}s) would "
                            f"pass the {max_elapsed:.0f}s retry budget after {attempt} attempt(s): {exc}",
                            status=status, attempts=attempt,
                            elapsed=time.monotonic() - call_started) from exc
                    log.debug(
                        "retrying after HTTP %s (%s): attempt %d/%d in %.2fs",
                        status, reason, attempt, budget, delay,
                    )
                    _wait(delay)
                    # A 5xx may have been processed before the error was
                    # generated; a 429 was rejected before it was.
                    if status is not None and status >= 500:
                        adopted = _ask_hook(before_retry)
                        if adopted is not None:
                            return adopted

                except TRANSPORT_ERRORS as exc:
                    metrics.METRICS.record(label or "api", time.monotonic() - started)
                    metrics.METRICS.refuse(label or "api")
                    # A multi-hour migration reliably sees connections reset,
                    # sockets time out and TLS renegotiate. None of these are
                    # HttpError, so every one of them used to permanently fail
                    # an item and cost a re-run to recover.
                    #
                    # The honest trade-off: a transport error raised mid-write
                    # may mean the call actually succeeded and the response was
                    # lost, so retrying can duplicate. That risk is not new --
                    # retrying a 500 on files.create has always carried it --
                    # and it is bounded by the same thing: id_mapping is
                    # written only after a confirmed create, so a duplicate
                    # shows up as an extra item, never as a lost one. Given the
                    # choice this codebase has made everywhere else, an
                    # occasional duplicate beats an item that silently is not
                    # there.
                    attempt += 1
                    # The box itself offline (Wi-Fi lost, DNS gone) is not a slow API: six quick retries
                    # gave up inside about a minute and ended a 16-hour DMS job (account 3, 14 Nov 2026,
                    # "Unable to find the server" ten minutes after the Wi-Fi dropped). Ride it out.
                    down = network_down(exc)
                    if down and network_down_since is None:
                        network_down_since = time.monotonic()
                    riding_out = down and time.monotonic() - network_down_since < NETWORK_DOWN_BUDGET_SEC
                    if attempt > max_retries and not riding_out:
                        # A distinct type, subclassing RuntimeError so every
                        # existing `except RuntimeError` still catches it.
                        # Callers that need to tell "the network died, and the
                        # write may or may not have landed" apart from "the
                        # API refused this" can now do so -- gmail_engine uses
                        # it to check whether a message arrived before
                        # retrying and duplicating it.
                        raise TransportExhausted(
                            f"exhausted {max_retries} retries on "
                            f"{type(exc).__name__}: {exc}"
                        ) from exc
                    delay = (min(60.0, 5.0 * (2 ** min(attempt - 1, 4))) if down else random.uniform(
                        0, min(max_delay, base_delay * (2 ** (attempt - 1)))))
                    if max_elapsed is not None and time.monotonic() - call_started + delay > max_elapsed:
                        raise RetryBudgetExceeded(
                            f"{type(exc).__name__} after {attempt} attempt(s), over the "
                            f"{max_elapsed:.0f}s retry budget: {exc}",
                            attempts=attempt, elapsed=time.monotonic() - call_started) from exc
                    log.debug("retrying after %s: attempt %d/%d in %.2fs",
                              type(exc).__name__, attempt, max_retries, delay)
                    time.sleep(delay)
                    adopted = _ask_hook(before_retry)
                    if adopted is not None:
                        return adopted

        @functools.wraps(fn)
        def counted(*args, **kwargs) -> T:
            try:
                return wrapper(*args, **kwargs)
            except Exception:
                metrics.METRICS.fail(label or "api")
                raise
        return counted

    return decorator


# ======================================================================
# Rate limiting — a thread-safe token bucket, one per (user, service).
# ======================================================================
class RateLimiter:
    def __init__(self, rate_per_sec: float, burst: int = 1):
        self.rate = max(float(rate_per_sec), 0.001)
        self.capacity = max(int(burst), 1)
        self._tokens = float(self.capacity)
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self, cost: float = 1.0) -> None:
        """Take `cost` tokens, waiting until they are available.

        `cost` exists because a batched API call is one round trip and many
        operations, and the quota counts the operations. A 20-grant Drive
        permissions batch charged as a single token let the real rate run 20x
        over whatever this was configured to allow -- which is why a limiter
        that was working correctly by its own reckoning still produced
        hundreds of thousands of quota rejections.

        Deliberately allowed to exceed `capacity`: a batch may legitimately
        cost more than the bucket's burst, and refusing it (or silently
        charging less) would put the cap back exactly where it was.
        """
        cost = max(float(cost), 0.0)
        if cost == 0.0:
            return
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = now - self._last
                self._last = now
                # Ceiling is max(capacity, cost), not capacity: a batch may
                # cost more than the bucket's burst, and capping accumulation
                # at `capacity` there means the balance can never reach the
                # cost and acquire() spins forever. Found by hanging.
                self._tokens = min(max(self.capacity, cost),
                                   self._tokens + elapsed * self.rate)
                if self._tokens >= cost:
                    self._tokens -= cost
                    return
                wait = (cost - self._tokens) / self.rate
            time.sleep(wait)


class AdaptiveRateLimiter(RateLimiter):
    """A bucket that finds the real ceiling instead of being told it.

    The fixed limiter had to be handed a number, and every number was a
    guess about someone else's project. Guessing low is invisible -- it
    just runs slow forever, and nothing in the logs says the quota was
    never the binding constraint. Guessing high produced the 127k failed
    ACL run. Neither error announces itself, which is exactly why this
    should not be a constant.

    So: additive increase, multiplicative decrease -- the same control law
    TCP uses on a link whose capacity it cannot ask about, for the same
    reason. Climb by `step` each clean interval, halve the moment Google
    says the word "quota", and never leave [floor, ceiling].

    Multiplicative decrease is what makes overshoot cheap. Backing off by
    a step would spend many more rejections walking down from a rate that
    is already too high, and every one of those is a real failed
    operation on someone's tenant, not a retry counter.

    The floor matters as much as the ceiling: a burst of 429s from a
    genuinely unrelated cause must not be able to drive the rate to zero
    and wedge the migration.

    AIMD alone has no memory, though: every recovery climbs straight back to (and a
    step past) the exact rate that just got it rejected, gets rejected again, and
    repeats -- a permanent sawtooth against the real ceiling, never a rate it holds.
    Live, that read as a pushback every ~37s, forever. `_ceiling_hint` (set by
    `penalise`, read by `_next_rate`) is the fix: the climb eases up to 95% of the
    last rejection point, holds there for two clean probes, and only then risks one
    real step past it -- proven clear, the hint is forgotten and it climbs on at
    normal speed; rejected again, a fresh (by then lower) hint is set immediately.

    That still lets the climb walk back past a real, known limit toward the
    constructor's own `ceiling` -- a guess made before anything about this project
    was known, deliberately set high so it is never the binding constraint (see
    drive_engine._project_limiter). `penalise` tightens `self.ceiling` itself the
    first time Google actually says no, permanently, to just under the rate that
    broke -- the class's own name finally meaning what it says: not "starts high
    and gets told off forever," but "finds the real number once and stops
    overshooting it."
    """

    def __init__(self, rate_per_sec: float, *, floor: float, ceiling: float,
                 step: float | None = None, growth: float = 0.10,
                 probe_after: float = 20.0,
                 burst: int = 1, on_change=None, decrease: float = 0.7,
                 debounce_window: float = 2.0):
        super().__init__(rate_per_sec, burst=burst)
        self.floor = max(float(floor), 0.001)
        self.ceiling = max(float(ceiling), self.floor)
        # Proportional, not a fixed increment.
        #
        # A flat +2/sec needs 380 probes -- over two hours at a 20s interval
        # -- to walk from 40 to 800, so a migration measured in hours would
        # spend most of itself below a rate it could have sustained the whole
        # time. Slow convergence on a controller is not a safety property; it
        # is just a slower way to arrive at the same place.
        #
        # A fraction of the current rate climbs geometrically where there is
        # obvious headroom and takes small steps near the top, which is the
        # shape wanted in both regions. `step`, when given, pins it flat --
        # the tests use that to assert exact arithmetic.
        self.step = float(step) if step is not None else None
        self.growth = max(float(growth), 0.0)
        self.probe_after = float(probe_after)
        # Bounded: >= 1 would never back off, <= 0 would stall the migration.
        self.decrease = min(max(float(decrease), 0.05), 0.95)
        self._on_change = on_change
        self.rate = min(max(self.rate, self.floor), self.ceiling)
        self._last_change = time.monotonic()
        self._rejections = 0
        # Which limit said no, by Google's reason: "quota pushback" alone could be a
        # per-project, per-user or sharing limit, and only one of those a quota request fixes.
        self._by_reason: dict[str, int] = {}
        self.last_reason: str | None = None
        self._backoffs = 0
        # Calls already in flight when the first rejection in a burst lands keep
        # arriving for a moment after -- every one of them blaming the SAME crossing,
        # not a fresh one. Without this, a genuinely concurrent migration compounds:
        # measured live, 11 different workers each called penalise() within 1.3s of
        # each other (14:25:56.403 to 14:25:57.738), each multiplying an ALREADY-JUST-CUT
        # rate by 0.7 again -- 278 to 5.0, one real crossing punished eleven times over
        # (0.7**11 =~ 2%), then a climb back from 5 instead of from a sensibly-reduced
        # number. `_rejections` still counts every one of them (that count is honest
        # reporting of how many calls Google actually refused); only the RATE and
        # CEILING changes are debounced to the first in the window.
        self.debounce_window = max(float(debounce_window), 0.0)
        self._last_penalty: float | None = None
        # Where Google most recently said no. Without this, every recovery climbs back to
        # (and a step past) the exact rate that just got it rejected, gets rejected again,
        # and repeats forever -- a permanent sawtooth, never a stable rate, and every peak
        # is a real burst of failures. See _near_hint_growth below.
        self._ceiling_hint: float | None = None
        self._clean_probes_at_hint = 0
        # Every rate change, (wall clock, rate after, "probe"|"backoff"), until
        # someone drains it. This is what draws the sawtooth: the climb is
        # probes, each drop is a pushback, and a snapshot every 15 s cannot
        # resolve either. Bounded, so a reader that never comes cannot grow it.
        self._events: deque = deque(maxlen=2000)

    def drain_events(self) -> list[tuple[float, float, str]]:
        """The rate changes since the last call, oldest first, then forgotten."""
        with self._lock:
            out = list(self._events)
            self._events.clear()
        return out

    def penalise(self, reason: str | None = None) -> float:
        """Called when the service rejected a call for quota.

        Backs off by `decrease`, not by half.

        Halving is TCP's factor, chosen where a dropped packet may mean the
        path is collapsing and overshoot is expensive. Here a 403
        rateLimitExceeded is retried and lands: measured across 41 hours of a
        live run, 5,050 of them produced zero failed items. Overshoot costs a
        retry; undershoot costs throughput -- and halving pays the expensive
        one to avoid the cheap one.

        What that looked like: 1,281 backoffs, one every two minutes, each
        halving a rate that had just been shown sustainable. Climbing back
        from 40 to 80/s takes about seven probes at 20-second intervals, so
        the limiter spent most of its life below a rate it had already
        proven, and 17 of 201 users finished in two days.

        0.7 keeps the multiplicative decrease that makes AIMD stable while
        cutting recovery to roughly three probes. Still multiplicative, so a
        genuinely over-driven rate still collapses quickly: three
        consecutive rejections take it to a third.

        The constructor's `ceiling` is a runaway guard, a number picked before this
        project's real limit was known -- see drive_engine._project_limiter's own
        comment on exactly that. It is deliberately set far above any expected real
        limit, so a run can sit flat against it for hours, never once pushed back,
        never finding out the real number is lower (confirmed live: 1,200/1,200,
        zero rejections, using ~7% of even that). The FIRST real rejection is the
        first fact this project has ever handed back about its own limit, so it
        tightens the hard ceiling itself, permanently, to just under it (the same
        95% margin `_next_rate` already holds a recovery to) -- not only the
        temporary `_ceiling_hint` below, which softens the climb back up but
        forgets itself after two clean probes and lets the rate walk straight back
        past the real limit toward the old guessed one. Ratchets down only: a
        second, lower rejection tightens it further; nothing ever loosens it back
        up, because a clean stretch is not evidence the true limit rose.

        Debounced against the same rejection being blamed eleven times over: see
        `debounce_window`'s own comment in __init__. `_rejections` always counts the
        call; the rate/ceiling change is applied only to the first one inside the
        window, everything closer than that to the last real change is the SAME
        crossing arriving late, not a fresh one.
        """
        with self._lock:
            self._rejections += 1
            self.last_reason = reason or "unknown"
            self._by_reason[self.last_reason] = self._by_reason.get(self.last_reason, 0) + 1
            now = time.monotonic()
            if (self._last_penalty is not None
                    and now - self._last_penalty < self.debounce_window):
                return self.rate
            self._last_penalty = now
            before = self.rate
            self.rate = max(self.floor, self.rate * self.decrease)
            self.ceiling = max(self.floor, min(self.ceiling, before * 0.95))
            self._last_change = now
            if self.rate < before:
                self._backoffs += 1
                # The rate a moment ago is where it broke -- remembered so the climb back
                # eases up to it instead of charging straight through at full speed again.
                self._ceiling_hint = before
                self._clean_probes_at_hint = 0
            changed = self.rate != before
            if changed:
                self._events.append((time.time(), self.rate, "backoff"))
        if changed and self._on_change:
            self._on_change("backoff", before, self.rate)
        return self.rate

    def _next_rate(self, inc: float) -> float:
        """Where the next probe lands: `self.rate + inc`, unless a recent rejection is
        remembered nearby, in which case the climb is eased -- see the class docstring
        and _ceiling_hint's own comment in __init__.

        Held at 95% of the hint (never quite touching it) for two clean probes -- long
        enough that the plateau itself is evidence, not a fluke -- then one real step is
        allowed through at normal speed either way, and the hint is forgotten: proven
        clear, it climbs on; rejected again, penalise() sets a fresh (and by then lower)
        one immediately.
        """
        if self._ceiling_hint is None:
            return min(self.ceiling, self.rate + inc)
        cap = self._ceiling_hint * 0.95
        if self.rate < cap:
            return min(cap, self.rate + inc)
        self._clean_probes_at_hint += 1
        if self._clean_probes_at_hint <= 2:
            return self.rate                      # hold the plateau; nothing changed yet
        self._ceiling_hint = None
        return min(self.ceiling, self.rate + inc)

    def acquire(self, cost: float = 1.0) -> None:
        # Probe upward only from inside the wait path, so an idle process
        # never drifts its rate up on the strength of having done nothing.
        with self._lock:
            if (self.rate < self.ceiling
                    and time.monotonic() - self._last_change >= self.probe_after):
                before = self.rate
                inc = (self.step if self.step is not None
                       else max(1.0, self.rate * self.growth))
                self.rate = self._next_rate(inc)
                self._last_change = time.monotonic()
                grew = (before, self.rate) if self.rate != before else None
                if self.rate != before:
                    self._events.append((time.time(), self.rate, "probe"))
            else:
                grew = None
        if grew and self._on_change:
            self._on_change("probe", *grew)
        super().acquire(cost)

    def stats(self) -> dict:
        with self._lock:
            return {"rate": round(self.rate, 2), "floor": self.floor,
                    "ceiling": self.ceiling, "rejections": self._rejections,
                    "rejectionsByReason": dict(self._by_reason),
                    "backoffs": self._backoffs, "decrease": self.decrease,
                    "ceilingHint": (round(self._ceiling_hint, 2)
                                    if self._ceiling_hint is not None else None)}


# ======================================================================
# Daily upload quota guard — persisted, so a process restart does not
# forget how much of the 750 GB/day cap has already been spent.
# ======================================================================
class DailyQuotaGuard:
    def __init__(self, db, target_user: str, cap_bytes: int):
        self.db = db
        self.target_user = target_user
        self.cap_bytes = cap_bytes
        self._lock = threading.Lock()

    def remaining(self) -> int:
        return max(0, self.cap_bytes - self.db.bytes_sent_24h(self.target_user))

    def reserve(self, n: int) -> None:
        with self._lock:
            remaining = self.remaining()
            if n > remaining:
                raise QuotaExhausted(
                    f"{self.target_user}: {n:,} bytes exceeds remaining "
                    f"{remaining:,} of {self.cap_bytes:,} daily cap"
                )
            self.db.add_bytes_sent(self.target_user, n)

    def refund(self, n: int) -> None:
        # Never more than one reservation can charge: a file bigger than a whole day
        # reserves the day, not its size (drive_engine._copier).
        n = min(n, self.cap_bytes)
        if n <= 0:
            return
        with self._lock:
            self.db.add_bytes_sent(self.target_user, -n)

    def exhaust(self) -> None:
        """Google refused before this guard did -- what the account sent outside this
        count is charged too, as of now, the latest it can have been sent -- so the account
        is spent until its bytes are a day old (Google's window rolls; see db._hour)."""
        with self._lock:
            self.db.add_bytes_sent(self.target_user, self.remaining())
