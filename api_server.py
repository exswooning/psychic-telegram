"""
api_server.py
=============
FastAPI + WebSocket control plane for the Migration Command Center.

Runs as its own process on its own port (default 8090). It does **not**
replace `webui.py` (stdlib, 8080) and does not import the migration engines
into its own process. Both of those are deliberate: the existing UI keeps
working, and a crash or a slow request here can never take down or stall a
migration that is mid-flight.

How this stays off the hot path
-------------------------------
The spec's real question is how an async API sits in front of blocking,
hours-long I/O without blocking. Four rules:

1. **Engines are subprocesses, never coroutines.** Starting a migration is
   `Popen(["python", "main.py", ...])`. No engine code runs in this event
   loop, so no engine call can stall it.
2. **Every DB read is read-only WAL.** A reader cannot take a lock a writer
   needs, so a dashboard refresh cannot slow a copy down. See
   `control_plane_db.ro()`.
3. **One tailer, N clients.** A single background task reads the ledger and
   broadcasts diffs. Fifty open browsers cost one DB read per tick, not
   fifty. This is the honest reading of "no polling": the *clients* never
   poll, the server tails once.
4. **Blocking calls go to a threadpool.** SQLite reads and `subprocess`
   dispatch run under `run_in_executor`, so a slow disk delays one request
   rather than the whole loop.

Security posture
----------------
Same as `webui.py`: binds 127.0.0.1 only, reached over an SSH tunnel. This
process can start migrations and revoke ACLs -- exposing it on a public
interface would hand over both tenants. `--host` exists and warns loudly.

Not stdlib
----------
`webui.py` promises no-pip-install. This process breaks that promise on
purpose, because hand-rolling WebSockets on `http.server` is not a
reasonable thing to maintain. Deps live in
`requirements-control-plane.txt`, separate from the engine's own, so the
migration path keeps its guarantee even when this does not.

    pip install -r requirements-control-plane.txt
    python3 api_server.py --port 8090
"""

from __future__ import annotations

import argparse
import asyncio
import shutil  # noqa: F401 -- used by its split-out modules (core.X) and by tests
from concurrent.futures import ThreadPoolExecutor
import hmac
from contextlib import asynccontextmanager
import json
from datetime import datetime
import datetime as _dt
import logging
import os
import re
import socket  # noqa: F401 -- used by its split-out modules (core.X) and by tests
import sqlite3
import subprocess
import threading
import sys
sys.modules.setdefault("api_server", sys.modules[__name__])  # its split-out modules import api_server as core, also when run as a script
import time
from typing import Any, Callable, Literal

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    from fastapi import (Cookie, Depends, FastAPI, Header, HTTPException, Query,
                         Request, Response, WebSocket, WebSocketDisconnect)  # noqa: F401 -- used by its split-out modules (core.X) and by tests
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse  # noqa: F401 -- used by its split-out modules (core.X) and by tests
    from pydantic import BaseModel, Field
except ImportError:  # pragma: no cover - import guard, not logic
    sys.exit("control plane needs: pip install -r requirements-control-plane.txt")

import accounts_auth
import account_context
import job_admission
import simple_status  # noqa: F401 -- used by its split-out modules (core.X) and by tests
import job_queue
import scheduled_runs
import job_supervisor
import ai_diagnostics
import control_plane_db as cpdb
import join_codes  # noqa: F401 -- used by its split-out modules (core.X) and by tests
import user_claims as user_claims_mod

SESSION_COOKIE = "bp_session"

PY = sys.executable
HERE = os.path.dirname(os.path.abspath(__file__))

# Poll interval for the single server-side ledger tailer. 1s keeps the UI
# sub-second-ish while costing one WAL read per second regardless of how
# many browsers are attached.
TAIL_INTERVAL_S = 1.0


# ======================================================================
# RBAC
#
# Deliberately simple and header-based, because the real access control is
# the SSH tunnel -- you cannot reach this port without already holding a key
# to the box. This layer exists to make *accidents* hard (a viewer cannot
# fat-finger a tenant wipe), not to resist an attacker who already has
# shell. Anything stronger would be security theatre over an ssh -L.
# ======================================================================
Role = Literal["admin", "viewer"]


def _roles() -> dict[str, Role]:
    """`CP_OPERATORS=alice:admin,bob:viewer`. Unlisted callers are viewers."""
    out: dict[str, Role] = {}
    for pair in os.getenv("CP_OPERATORS", "").split(","):
        if ":" in pair:
            name, role = pair.split(":", 1)
            if name.strip():
                out[name.strip()] = "admin" if role.strip() == "admin" else "viewer"
    return out


class Operator(BaseModel):
    name: str
    role: Role
    # Set when this request carries a valid Bitport account session
    # (bp_session cookie), None on the older X-Operator/SSH-tunnel path.
    # Every existing endpoint already takes `op: Operator = Depends(operator)`
    # -- adding this field here, rather than a second dependency, means
    # every one of them gets account scoping for free the moment it starts
    # reading op.account_id, with no change to its own signature.
    account_id: int | None = None
    # Both populated straight from the same accounts row operator() already
    # fetches below to resolve account_id -- a second query in
    # require_active_subscription()/require_superadmin() would just re-read
    # what's already in hand. True/False (not "unknown") for the
    # X-Operator/SSH-tunnel path: that's the operator himself, never a
    # billed client, so neither check should ever have anything to refuse
    # him for.
    subscription_active: bool = True
    is_superadmin: bool = False
    # Same True-for-the-operator default and same populate site as the two
    # fields above -- see accounts_auth.set_seed_enabled()'s own docstring
    # for why this is opt-in (DEFAULT 0), the opposite polarity from
    # subscription_active.
    seed_enabled: bool = True
    # The signed-in login itself. account_id is the MIGRATION the request is about:
    # the login's own, or one it owns that the browser chose (X-Bitport-Migration;
    # ?bp_migration= on the websocket, which cannot carry a header). Anything about
    # the login -- who it is, deleting yourself -- reads this, never account_id.
    login_id: int | None = None
    # The browser chose that migration, so it wins over "whichever is running".
    chosen: bool = False


def _operator_token_ok(presented: str) -> bool:
    """Does this request carry the operator shared secret?

    Fail closed: with BITPORT_OPERATOR_TOKEN unset there is no secret to
    match, so no header claim is honoured. That is the safe default for a
    publicly reachable host, and the SSH-tunnel deployment simply sets it.
    """
    expected = os.getenv("BITPORT_OPERATOR_TOKEN", "").strip()
    if not expected:
        return False
    return hmac.compare_digest((presented or "").strip(), expected)


async def operator(x_operator: str = Header(default=""),
                   x_operator_token: str = Header(default=""),
                   bp_session: str = Cookie(default=""),
                   x_bitport_migration: str = Header(default=""),
                   bp_migration: str = Query(default="")) -> Operator:
    # A real signed-in account always wins over the header: the header is
    # the honor-system SSH-tunnel path, the cookie is an actual verified
    # credential. A request presenting both is trusting the cookie, not the
    # header claim of who it is.
    if bp_session:
        account_id = accounts_auth.resolve_session(bp_session)
        if account_id is not None:
            account = accounts_auth.get_account(account_id)
            # Both name and email in the one actor string this ends up
            # logged under (operator_actions_log.actor is a single TEXT
            # column) -- a name alone is not unique across accounts, an
            # email alone loses the human-readable part of "who did this".
            name = (f"{account['name']} <{account['email']}>" if account
                    else f"account #{account_id}")
            superadmin = bool(account["is_superadmin"]) if account else False
            asked = (x_bitport_migration or bp_migration).strip()
            migration = accounts_auth.pick_migration(account_id, superadmin, asked)
            # An account is always "admin" of its own resources -- there is
            # no team/role concept yet (see accounts_auth.py's docstring);
            # role here governs THIS account's own data only, never anyone
            # else's, which is what actually keeps require_admin() safe to
            # reuse unchanged for account-scoped write endpoints.
            return Operator(
                name=name, role="admin", account_id=migration, login_id=account_id,
                chosen=bool(asked) and str(migration) == asked,
                # account can be None if the session outlived its account
                # row (see auth_me's own comment on the same situation) --
                # default to the operator-safe True/False rather than
                # crashing on a dict index into None.
                subscription_active=bool(account["subscription_active"]) if account else True,
                is_superadmin=superadmin,
                seed_enabled=bool(account["seed_enabled"]) if account else True,
            )
    # The X-Operator header is a CLAIM, not a credential: a name in
    # CP_OPERATORS is not a secret, so on a reachable host anyone who
    # guessed it was that operator -- and with aryan:admin shipped in the
    # systemd unit, an admin. Unsetting the value fixed that host and left
    # the mechanism, so the next person to set it reopens the same hole.
    #
    # It now costs a shared secret, exactly like node_auth: the claim is
    # honoured only when X-Operator-Token matches BITPORT_OPERATOR_TOKEN.
    # Unset, the header grants nothing at all -- fail closed, so a host that
    # never configures this cannot be talked into trusting a header.
    #
    # compare_digest rather than ==, for the same reason node_auth uses it.
    name = (x_operator or "").strip() or "anonymous"
    if name != "anonymous" and _operator_token_ok(x_operator_token):
        return Operator(name=name, role=_roles().get(name, "viewer"),
                        account_id=None)
    return Operator(name="anonymous", role="viewer", account_id=None)


def require_admin(op: Operator) -> None:
    if op.role != "admin":
        raise HTTPException(403, f"{op.name!r} is a viewer; this action needs admin")


def require_login(op: Operator) -> None:
    """For endpoints that only make sense for a signed-in SaaS account
    (nothing to provision/seed for an anonymous request), as distinct from
    require_admin -- an unauthenticated caller on the legacy X-Operator path
    can still be role='viewer', which require_admin already rejects, but
    that rejection message ("needs admin") would be misleading here."""
    if op.account_id is None:
        raise HTTPException(401, "sign in required")


def require_reader(op: Operator) -> None:
    """Refuse a caller presenting no credential of any kind.

    Distinct from require_login, which demands a real SaaS account and so
    would retire the documented X-Operator path that an operator on an SSH
    tunnel uses; and from require_admin, which would stop a viewer reading,
    which the role exists to allow.

    The hole this closes is narrower and worse than either: operator()
    turns an absent or unrecognised X-Operator into role="viewer", so every
    caller on the public internet already WAS a viewer. Live, with no
    cookie and no header, /api/v2/failures returned user email addresses,
    Drive file ids and error text, /api/v2/actions returned the operator
    audit log, and /api/v2/dwd/status returned the OAuth client id and the
    tenant's granted scopes.

    NOTE: a name listed in CP_OPERATORS is not a secret, so this is only a
    real credential on a trusted network. On a publicly reachable host the
    session cookie is the only one -- see the deployment notes.
    """
    if op.account_id is None and op.name not in _roles():
        raise HTTPException(401, "sign in required")


def require_active_subscription(op: Operator) -> None:
    """The manual v1 billing gate -- see accounts_auth.set_subscription_active
    and Pricing.tsx's "no card required to start" copy: an operator flips
    this by hand, there is no Stripe webhook yet. An account with
    subscription_active=0 can still sign in and view its own data (nothing
    here touches reads), it just cannot start a privileged write action.

    account_id in (None, 1) is exempt -- that's the operator's own
    SSH-tunnel/legacy path, not a client. account 1
    (bootstrap_legacy_account) can never actually be logged into anyway --
    its password is intentionally unusable -- but the exemption is kept
    explicit rather than relying on that being true forever.
    """
    if op.account_id in (None, 1):
        return
    if not op.subscription_active:
        raise HTTPException(402, "subscription inactive")


def require_superadmin(op: Operator) -> None:
    """Stronger than require_admin: that just means 'admin of my own
    account's data', which every signed-in client already is. This is for
    the small number of endpoints that touch *other* accounts (the admin
    dashboard's subscription toggle) -- being logged in is not enough."""
    if not op.is_superadmin:
        raise HTTPException(403, f"{op.name!r} is not a superadmin")


# ======================================================================
# Request models -- `reason` is required on every write, by type.
#
# Putting it in the base model rather than each endpoint means a new write
# endpoint cannot forget it: you physically cannot declare one without
# inheriting the field.
# ======================================================================
class WriteAction(BaseModel):
    reason: str = Field(min_length=3, description="Reason Code. Logged, required.")


class RunVerification(WriteAction):
    account_id: int | None = None
    users: list[str] = []
    # None: the account's usual sample of each kind of item. A number: that many.
    # 0: every item the ledger paired -- the honest, slow check.
    limit: int | None = Field(default=None, ge=0)
    # [] = every service; a list (drive, gmail, ...) checks only those, e.g. after a change that touched one.
    services: list[str] = []
    # False: check only -- nothing is written and automatic repair is left as it is
    # (a first-pass benchmark must measure the run, not the run plus its repairs).
    repair: bool = True


class SetRepairPolicy(WriteAction):
    account_id: int | None = None
    enabled: bool


class StartMigration(WriteAction):
    # "all", matching main.py's own default. Defaulting to Drive alone meant
    # a caller that did not name services silently migrated one of six, and
    # a tenant's Chat, Contacts and Tasks were simply never copied -- with
    # nothing in the result saying they had been left behind.
    #
    # Safe to widen because the delegation gate runs first and checks the
    # scopes THIS configuration will request (scope_guard, via
    # _gate_on_delegation): a tenant missing the Chat scopes is stopped
    # before anything moves, naming the scope, rather than failing mid-run.
    services: list[str] = Field(default_factory=lambda: ["all"])
    users: list[str] = Field(default_factory=list)   # empty = whole batch
    # Which migration to run. None means the caller's own account; the
    # console sends the id of the migration on screen.
    account_id: int | None = None
    dry_run: bool = False
    # Who moves the mail.
    #   engine  this tool moves all of it (also used for bounded samples).
    #   dms     Google's Data Migration Service moves all of it; this run
    #           migrates everything else.
    #   split   default for full mail runs: scan all source messages, copy changed-link
    #           mail, then DMS imports the mailbox. Counts do not prove 1:1 fidelity.
    mail_mode: Literal["engine", "dms", "split"] | None = None
    # Split mail's link scan: "search" (Gmail's own search names the candidates; only
    # their bodies are read) or "exhaustive" (every message read). None = this
    # server's MAIL_LINK_SCAN, "search" unless set. Ignored by engine and dms.
    mail_link_scan: Literal["search", "exhaustive"] | None = None
    # A SAMPLE run: consider at most this many items of each service per user
    # (the first N found), and leave the users UNFINISHED so the next full
    # migration still copies the rest. For a quick copy small enough to check one to
    # one. Always the engine, and always ordered.
    sample: int | None = Field(default=None, ge=1, le=1000)
    # Start the DMS on its own, for the mail modes that leave mail to it: after a clean
    # whole-tenant `split` run, alongside a `dms` run. It only asks the source admin to
    # approve a connection and waits (dms_migrate.py --apply --watch); nothing moves
    # until they do. Ignored for `engine`, a sample, a dry run or a chosen few users.
    dms_after: bool = True
    # How Drive content moves. Left out, this account gets the server's own default
    # (config.TRANSFER_MODES via TRANSFER_MODE), same as every caller got before this
    # field existed. `download_upload` streams every file's bytes through THIS host
    # (works across any two tenants, but is bounded by this box's own CPU/network --
    # confirmed live: a rate limiter sitting at its own ceiling with 34 calls/sec
    # actually achieved out of 1,200 allowed). `server_side` asks Drive to copy the
    # file itself (files.copy), never touching this host -- but needs a staging shared
    # drive per user (drive_engine._ensure_staging_drive) that grants the SOURCE-domain
    # user organizer access to a drive on the TARGET tenant, which depends on that
    # tenant's external-sharing settings actually allowing it. `link_flip` (deprecated,
    # benchmark-only -- briefly makes the source file public) is deliberately not
    # offered here at all. `move` moves the file itself through that staging drive: it
    # LEAVES the source (no copy, no 750 GB a day, the same id, revisions and comments),
    # so it is launched only with `confirm_move` set to "MOVE", and refused before
    # anything moves unless the source admin lets content leave (main._gate_on_move).
    transfer_mode: Literal["download_upload", "server_side", "move", "adaptive"] | None = None
    confirm_move: str | None = None
    # Repoint Drive links in mail and events this tool already copied before their
    # Drive files had migrated (REDO_UNREWRITTEN_LINKS): a message is trashed and
    # inserted again, an event is edited in place, and anything with nothing to
    # repoint is left alone. Re-reads every message, so it is for a chosen few users.
    redo_links: bool = False
    # Tuning for measured runs (the perf plan): each overrides the job's own
    # sizing for this launch only, as an env var, like transfer_mode. None =
    # the job sizes itself. USER_WORKERS is also main.run_batch's explicit pin,
    # so a value here is never re-sized away between passes.
    user_workers: int | None = Field(default=None, ge=1, le=64)
    drive_file_workers: int | None = Field(default=None, ge=1, le=16)
    # 0 = no cap (every user's mappings stay cached), the "unlimited" arm.
    mapping_cache_user_cap: int | None = Field(default=None, ge=0, le=100_000)
    # OS processes each pass is split across (MIGRATE_PROCESSES): past the
    # interpreter lock that holds one process to ~1.1 cores.
    processes: int | None = Field(default=None, ge=1, le=8)
    # "full": every email the engine writes is read back and compared while its source is still in
    # memory, and a receipt kept (migration_checks.verify_written_mail) -- so the later 1:1 check reads
    # labels and headers only (info@: 40,290 emails in 165 s). The benchmark's winning arm ran this
    # way. None = this server's MAIL_COMPLETION_CHECK ("counts").
    mail_completion_check: Literal["counts", "full"] | None = None
    # True: no 1:1 check inside the run (FIRST_PASS_ACCEPTANCE and VERIFY_ON_COMPLETE off); run the
    # check as its own job afterwards. 45 users at once, each checked in-process as it finished,
    # filled 19 GB RAM + 5 GB swap (account 3, 9 Nov 2026) -- a native Sheet's compare reads it whole.
    checks_after_run: bool | None = None
    # Mail inside ONE mailbox: workers and calls a second. The defaults (4 workers, 3/s) hold a mailbox to
    # about 1 email a second -- 35 of Gmail's 250 quota units a second; info@ (40,180 emails) alone was
    # an 11-hour tail on account 3 (9 Nov 2026). 15/s is about 5 emails a second, 175 units.
    mail_workers: int | None = Field(default=None, ge=1, le=16)
    per_user_qps: float | None = Field(default=None, ge=1, le=40)
    # Turn on every optional pass whose scopes are granted (fidelity.py): each
    # one off is data a whole-tenant run leaves behind. Checked per launch with
    # a token mint, because one ungranted scope fails every call in the run.
    full_fidelity: bool = True
    # Opt a selected-user recovery run into the durable phase record. Ordinary
    # selected-user runs stay out of the account-wide Run phases history.
    record_phases: bool = False


def _tuning_env(body: StartMigration, env: dict | None) -> dict | None:
    """StartMigration's tuning fields as the env vars the job reads."""
    extra = {name: str(val) for name, val in (
        ("USER_WORKERS", body.user_workers),
        ("DRIVE_FILE_WORKERS", body.drive_file_workers),
        ("MAPPING_CACHE_USER_CAP", body.mapping_cache_user_cap),
        ("MIGRATE_PROCESSES", body.processes),
        ("MAIL_COMPLETION_CHECK", body.mail_completion_check),
        ("MAIL_WORKERS", body.mail_workers),
        ("PER_USER_QPS", body.per_user_qps),
        ("FIRST_PASS_ACCEPTANCE", "false" if body.checks_after_run else None),
        ("VERIFY_ON_COMPLETE", "false" if body.checks_after_run else None)) if val is not None}
    return {**(env or os.environ), **extra} if extra else env


class TrimFillerRequest(WriteAction):
    """Bring accounts back down to their own storage share by deleting the
    seeder's filler (and nothing else). A preview unless `apply`."""
    confirm_domain: str
    account_id: int | None = None
    users: str = ""          # comma-separated localparts; blank = every account
    apply: bool = False


class StartDelta(WriteAction):
    """An incremental catch-up pass over the same tenant pair.

    Separate from migrate rather than a flag on it, mirroring the CLI: the
    two answer different questions. migrate copies everything not yet in the
    ledger; delta re-asks the source what CHANGED in a recent window, which
    is what you run repeatedly between a bulk copy and a cutover, and once
    more after the cutover window closes.
    """
    services: list[str] = Field(default_factory=lambda: ["all"])
    users: list[str] = Field(default_factory=list)   # empty = whole batch
    # How far back to ask. None = to the start of the last run that read everything (catch_up.window_days).
    days: int | None = Field(default=None, ge=1, le=90)
    # Start then instead of now, once: an ISO time with an offset or Z, as ScheduleMigration's.
    run_at: str | None = None
    # Who moves the mail, as for a migration. None = split whenever Gmail is in the run: the engine moves
    # only mail carrying a Drive link (rewritten, held link mail retried once its file exists) and the
    # DMS the rest. A delta without it moved every new message by the engine (a. -> b., 8 Dec 2026) and
    # never retried a held link mail.
    mail_mode: Literal["engine", "dms", "split"] | None = None
    # Then Google's import for the mail the Delta left to it, and the import's count check copies a small gap
    # (MAIL_GAP_REPAIR_MAX): the client catch-up that took a hand-written box script (lesson 83). Split mail only.
    catch_up: bool = False
    # Which migration to run against. None means the caller's own account,
    # which is what a tenant self-serving always wants; the console sends the
    # id of the migration on screen, because a superadmin is usually looking
    # at somebody else's.
    account_id: int | None = None
    # The last run of a migration (after a domain switch): no import follows it, so its mail check copies
    # every missing message instead of naming more than MAIL_GAP_REPAIR_MAX of them (lesson 81).
    final: bool = False


class JobSignal(WriteAction):
    # SIGKILL instead of SIGINT. Only for a job that took the interrupt and is
    # still running -- see job_stop.
    force: bool = False


class RetryItem(WriteAction):
    source_user: str
    item_id: str


class RevertPublic(WriteAction):
    tenant: Literal["source", "target"] = "target"
    confirm: str = Field(description="must be the literal string REVERT")


class BuildIdentityMap(WriteAction):
    """Derive identity_map from the two tenants' directories.

    include_missing is the flag that makes provisioning possible at all on a
    fresh target: without it, auto-mapping only pairs accounts that ALREADY
    exist on both sides, and provision-users only creates accounts already in
    identity_map -- so neither command can start the other. A target holding
    one account maps one of the source's 201 users and then correctly
    reports nothing to create.
    """
    include_missing: bool = True
    account_id: int | None = None


class StartProvision(WriteAction):
    """Create missing accounts for identity_map entries on one tenant.

    Target users use source-backed profiles, including existing accounts.
    This delegates to the same provisioning implementation as migration.
    """
    tenant: Literal["source", "target"] = "target"
    dry_run: bool = False


class SyncUserProfiles(WriteAction):
    account_id: int | None = None
    dry_run: bool = True


class StartBenchmark(WriteAction):
    """A full benchmark: wipe target -> reset ledger -> migrate -> audit.

    `confirm_domain` must equal TARGET_DOMAIN and is echoed straight into
    reset_target.py, which checks it again itself. Two independent checks on
    the one parameter that decides which tenant gets emptied.
    """
    label: str = Field(min_length=1, description="benchmark id, e.g. B5")
    confirm_domain: str = Field(description="must match TARGET_DOMAIN")
    services: str = "drive"
    # The speed knobs under test. Defaults reproduce the current serial
    # baseline, so an operator who changes nothing measures the same thing
    # the last run measured.
    drive_file_workers: int = Field(default=1, ge=1, le=16)
    drive_write_qps: float = Field(default=3.0, gt=0, le=10)
    skip_wipe: bool = False


# ======================================================================
# WebSocket hub
# ======================================================================
class Hub:
    """Fan-out to connected clients. A dead socket is dropped, never retried:
    the browser reconnects and re-syncs from the snapshot on connect."""

    def __init__(self) -> None:
        # Which tenant each socket belongs to. A bare set fanned every frame
        # out to everyone: the tailer pushed one account's per-user progress
        # to every connected browser, so a tenant watching their own idle
        # migration saw somebody else's users go by.
        self._clients: dict[WebSocket, int | None] = {}
        self._lock = asyncio.Lock()

    async def join(self, ws: WebSocket, account_id: int | None = None) -> None:
        await ws.accept()
        async with self._lock:
            self._clients[ws] = account_id

    async def leave(self, ws: WebSocket) -> None:
        async with self._lock:
            self._clients.pop(ws, None)

    async def accounts(self) -> set:
        """Tenants with somebody watching, so the tailer builds one payload
        per audience instead of one payload for everybody."""
        async with self._lock:
            return {a for a in self._clients.values() if a is not None}

    async def broadcast(self, event: dict, account_id: int | None = None) -> None:
        """account_id=None is genuinely global (node heartbeats, tailer
        errors). Anything derived from a tenant's ledger must name it."""
        payload = json.dumps(event, default=str)
        async with self._lock:
            targets = [ws for ws, acct in self._clients.items()
                       if account_id is None or acct == account_id]
        for ws in targets:
            try:
                await ws.send_text(payload)
            except Exception:  # noqa: BLE001 - a closed socket is normal
                await self.leave(ws)


HUB = Hub()


# job_admission.py job names THIS process admits (migrate_start's and
# migrate_delta's _run_admitted, full_setup_start's inlined try_admit) --
# the only ones _reconcile_active_jobs below has any business releasing.
#
# 'delta' joined this set when the delta endpoint was added, and it had to:
# a name that is admitted but never reconciled leaks its slot permanently
# the first time the API restarts under a running job, and the cap is
# machine-wide, so one leaked slot is half the capacity gone with nothing
# visible to explain it.
#
# Still not 'discover': nothing here admits under that name, and releasing
# a slot this process did not take is how one job frees another's.
# This module logged through a name it never defined. Two handlers written to
# swallow an error -- the schema check and the test-run launcher -- would have
# raised NameError from inside the except block instead, turning a handled
# failure into an unhandled one at exactly the moment something was already
# wrong.
log = logging.getLogger("api_server")

_OWNED_JOB_NAMES = account_context.OWNED_JOB_NAMES


REATTACH_POLL_SEC = 30


def _alive_as(pid: int, argv: list[str]) -> bool:
    """`pid` is running AND is still this job: a pid is reused, so its command line must name the job's script."""
    script = next((a for a in argv if a.endswith(".py")), None)
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmd = f.read().replace(b"\0", b" ").decode(errors="replace")
    except OSError:                  # no /proc (macOS): ask ps
        cmd = subprocess.run(["ps", "-p", str(pid), "-o", "args="], capture_output=True, text=True).stdout
    return bool(script) and script in cmd


def _job_follow_ons(job_name: str, argv: list[str], then: str | list[str] | None) -> list[str]:
    kinds = [then] if isinstance(then, str) else then or []
    if job_name == "verify" and "parity-gate" not in kinds:
        # Every check re-saves the gate's verdict. Saved only after the import's check, infinex's read 1 of 3 at parity
        # while a later full check had made it 2 of 3, and its incident would stay open once the last difference was
        # fixed by a repair's re-check (lesson 131). A check exits 0 whenever it ran, so this follows every one.
        kinds = [*kinds, "parity-gate"]
    if job_name != "migrate" or not kinds:
        return kinds
    selected = [argv[i + 1] if i + 1 < len(argv) else "" for i, arg in enumerate(argv) if arg == "--user"]
    selected.extend(arg.partition("=")[2] for arg in argv if arg.startswith("--user="))
    if selected:
        # Persisted queue and admission rows may still carry tenant-wide follow-ons.
        return [kind for kind in kinds if kind.startswith(("tally@", "tally-check@"))
                and set(_follow_users(kind)) == set(selected)]
    return kinds


def _finish_reattached(row: dict) -> None:
    """A job whose waiter died with the last API process has ended: record it, free its slot, and run its
    follow-ons -- only on an exit code the job itself recorded as 0 (job_exit). Unknown is never clean."""
    import job_exit
    import run_watch
    started = 0.0
    try:
        started = datetime.fromisoformat(str(row["started_at"]).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        pass
    rc = job_exit.read(row["pid"], since=started)
    try:
        run_watch.record_finished(row["account_id"], row["job_name"], rc, row["pid"],
                                  started_at=row["started_at"])
    except Exception as exc:      # noqa: BLE001 - recording must never block the release
        print(f"could not record the exit of reattached {row['job_name']!r}: {exc}", flush=True)
    kinds = _job_follow_ons(row["job_name"], row["argv"], row["then"]) if rc == 0 else []
    owed = _owe(row["account_id"], row["job_name"], kinds) if kinds else []
    job_admission.release(row["account_id"], row["job_name"])
    if rc == RESUMABLE_EXIT and row["job_name"] in RESUMABLE_JOBS:
        # ponytail: the child's own launch env is not persisted; the resume runs with this process's env and the
        # same argv. Persist env in active_jobs if a per-launch env setting ever has to survive a resume.
        threading.Thread(target=_resume_after_memory_pause, daemon=True, name=f"resume-{row['job_name']}",
                         args=(row["argv"], row["account_id"], row["job_name"], None, row["then"], row["pid"],
                               started)).start()
        print(f"reattached {row['job_name']!r} (pid {row['pid']}) paused for memory: resuming when calm", flush=True)
        return
    if rc != 0:
        print(f"reattached {row['job_name']!r} (pid {row['pid']}) ended rc={rc}: its follow-ons "
              f"{row['then']} were not started", flush=True)
        return
    _run_follow_ons(row["account_id"], row["job_name"], kinds, owed)


def _owe(account_id: int | None, job_name: str, kinds: list[str]) -> list[int | None]:
    """Write the follow-ons down before the slot is freed (follow_ons.py, lesson 129); never block on it."""
    try:
        import follow_ons
        return list(follow_ons.owe(account_id, job_name, kinds))
    except Exception as exc:      # noqa: BLE001 - recording must never block the release
        print(f"could not record the follow-ons owed by {job_name!r}: {exc}", flush=True)
        return [None] * len(kinds)


def _run_follow_ons(account_id: int | None, job_name: str, kinds: list[str], owed: list[int | None]) -> None:
    """Each follow-on in turn, each marked started once it has: one failing never blocks the next."""
    import follow_ons
    for kind, row_id in zip(kinds, owed):
        try:
            _follow_on(kind, account_id)
            detail = "started"
        except Exception as exc:      # noqa: BLE001 - one follow-on must never wedge the waiter or block the next
            print(f"follow-on {kind!r} after {job_name!r} failed: {exc}", flush=True)
            detail = f"failed: {exc}"
        if row_id is not None:
            try:
                follow_ons.started(row_id, detail)
            except Exception as exc:      # noqa: BLE001
                print(f"could not mark follow-on {kind!r} started: {exc}", flush=True)


def _start_owed_follow_ons() -> int:
    """Start-up: the follow-ons a finished job owed when the last API process died before starting them."""
    import follow_ons
    rows = follow_ons.pending()
    for r in rows:
        print(f"follow-on {r['kind']!r} owed by {r['after_job']!r} (account {r['account_id']}) since "
              f"{r['owed_at']}: starting it now", flush=True)
        _run_follow_ons(r["account_id"], r["after_job"], [r["kind"]], [r["id"]])
    return len(rows)


def _reattach_follow_ons(poll: float | None = None) -> int:
    """Startup: every admitted job with follow-ons whose waiter died with the last API process. One that has
    ended is finished now; one still running gets a waiter that watches its pid. Returns how many were found."""
    rows = job_admission.with_follow_ons()
    for row in rows:
        if not _alive_as(row["pid"], row["argv"]):
            _finish_reattached(row)
            continue

        def watch(row=row):
            while _alive_as(row["pid"], row["argv"]):
                time.sleep(poll or REATTACH_POLL_SEC)
            _finish_reattached(row)
        threading.Thread(target=watch, daemon=True, name=f"reattach-{row['job_name']}-{row['pid']}").start()
        print(f"reattached to {row['job_name']!r} (pid {row['pid']}); follow-ons {row['then']} run when it "
              "ends cleanly", flush=True)
    return len(rows)


def _reconcile_active_jobs() -> None:
    """Startup only, mirrors webui.py's own function of the same name: a
    fresh process has admitted nothing itself, so any job_admission.py row
    for a job type THIS process owns is orphaned unless the underlying
    child (protected from the restart itself by KillMode=process) is still
    actually alive. Without this, a restart mid-migrate or mid-full-setup
    permanently wedges job_admission's one shared capacity slot -- every
    later seed/migrate/full-setup attempt, from any account, refuses with
    "capacity is full" for a job that finished (or died) long ago.
    """
    try:
        active = job_admission.list_active()
    except Exception:  # noqa: BLE001 - best-effort, must not block startup
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return
    owned = [row for row in active if row.get("job_name") in _OWNED_JOB_NAMES]
    if not owned:
        return
    try:
        ps_out = subprocess.run(["ps", "-eo", "args="], capture_output=True,
                                text=True, timeout=5).stdout
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return
    for row in owned:
        name = row["job_name"]
        needle = "full_setup.py" if name == "full_setup" else "main.py"
        if any(needle in ln and "grep" not in ln for ln in ps_out.splitlines()):
            continue
        job_admission.release(row.get("account_id"), name)
        print(f"released orphaned job_admission row: account={row.get('account_id')} "
              f"job={name!r} (no matching process found at startup)", flush=True)


def _reconcile_inventory_scans() -> None:
    """Any scan claiming to run when this process starts is orphaned.

    Deep scans run in threads inside this process, so a fresh process cannot
    have one in flight -- by definition. Marking them on startup is exact,
    where the heartbeat timeout is only eventually right: without this a
    deploy left the panel waiting the full staleness window (15 minutes)
    before it could even offer to start again, on top of the work it had
    just thrown away.

    Best-effort. A scan status file is not worth failing startup over.
    """
    root = os.path.join(HERE, "logs")
    if not os.path.isdir(root):
        return
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            if not (name.startswith("inventory-scan-") and name.endswith(".json")):
                continue
            path = os.path.join(dirpath, name)
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                if not data.get("running"):
                    continue
                data.update({
                    "running": False, "interrupted": True,
                    "error": ("the scan was interrupted when the server "
                              "restarted. Nothing was changed; start it "
                              "again."),
                })
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(data, fh)
                os.replace(tmp, path)
            except Exception:      # noqa: BLE001 - never block startup
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)
                continue


def _reconcile_full_setup_state() -> None:
    """A full_setup run killed mid-flight leaves its state file saying
    {"running": true} with no phases, and nothing ever rewrites it -- the
    child was killed, so it could not.

    full_setup_status decides "running" by a live ps-grep, so it correctly
    reports the process as gone; but the state file with no "phases" is
    neither a result nor progress, so the wizard shows neither an outcome
    nor a way forward and sits at its last checkpoint. Seen for real this
    session: every API restart (each deploy) kills an in-progress setup,
    and KillMode=process protects the child from the restart only while it
    is genuinely still working -- a run interrupted at the gcloud phase is
    not.

    Mirror of _reconcile_inventory_scans: turn the orphan into an explicit
    interrupted RESULT (phases present, so the status endpoint surfaces it)
    that says plainly what happened and that nothing was changed. Never
    fatal: a stuck wizard is better fixed late than a control plane that
    will not start.
    """
    root = os.path.join(HERE, "logs")
    if not os.path.isdir(root):
        return
    try:
        ps_out = subprocess.run(["ps", "-eo", "args="], capture_output=True,
                                text=True, timeout=5).stdout
    except Exception:      # noqa: BLE001
        ps_out = ""
    alive = any("full_setup.py" in ln and "grep" not in ln
                for ln in ps_out.splitlines())
    # os.walk, not listdir: a run started for a specific account lands in
    # logs/<account_id>/full-setup-<side>.json (see _full_setup_state_path),
    # so a flat scan of logs/ would miss every per-account run and only
    # catch the legacy X-Operator path at the top level. Mirrors
    # _reconcile_inventory_scans, which walks for the same reason.
    for dirpath, _dirs, files in os.walk(root):
      for name in files:
        # The live state file, not the .partial checkpoint or the .err log.
        if not (name.startswith("full-setup-") and name.endswith(".json")):
            continue
        path = os.path.join(dirpath, name)
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not data.get("running"):
            continue
        # A run still genuinely in flight must be left alone. ps cannot say
        # WHICH side is alive from args= only, so if any full_setup is
        # running this is skipped -- it will be reconciled on the next
        # restart when nothing is, and the ps-grep in the status endpoint
        # keeps the UI honest in the meantime.
        if alive:
            continue
        # A run that FINISHED leaves this marker too: its result goes to the .partial
        # beside it and nothing rewrites the marker. Live: a target setup that verified
        # 22/22 scopes read "interrupted" after the next deploy. Promote that result.
        try:
            with open(path + ".partial", encoding="utf-8") as fh:
                done = json.load(fh)
        except (OSError, ValueError):
            done = None
        if isinstance(done, dict) and "phases" in done:
            done.setdefault("domain", data.get("domain"))
            tmp = path + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(done, fh)
                os.replace(tmp, path)
            except OSError:
                pass
            continue
        result = {
            "running": False, "interrupted": True, "phases": [], "domain": data.get("domain"),
            "error": ("this setup run was interrupted when the server "
                      "restarted before it finished. Nothing was changed on "
                      "your tenant that a re-run will not simply redo -- "
                      "start it again."),
        }
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(result, fh)
            os.replace(tmp, path)
            print(f"reconciled orphaned full-setup state: {name} "
                  "(marked interrupted, no process found)", flush=True)
        except OSError:
            continue


@asynccontextmanager
def _ensure_account_schemas() -> None:
    """Bring every account ledger up to the current schema at startup.

    Schema additions only take effect when something opens a ledger
    READ-WRITE, and this server reads them read-only. So a deploy that added
    a table or a view left every existing account broken until some other
    process happened to open its database -- which for a tenant between
    migrations may be never.

    Found the hard way: audit_counts shipped, the API queried it, and the
    live ledger answered "no such table" because the migration process had
    opened that file before the deploy and nothing since had.

    Opening MigrationDB applies the schema and the column upgrades, all of
    which are IF NOT EXISTS and cheap. Failures are logged per account and
    never raised: one unreadable ledger must not stop the control plane from
    starting for everyone else.
    """
    from db import MigrationDB
    try:
        accounts = accounts_auth.list_accounts()
    except Exception as exc:      # noqa: BLE001
        log.warning("could not enumerate accounts for schema check: %s", exc)
        return
    for acct in accounts:
        aid = acct.get("id") if isinstance(acct, dict) else acct
        try:
            from config import Settings
            path = Settings(account_id=aid).db_path
            if not path or not os.path.isfile(path):
                continue
            MigrationDB(path).close()
        except Exception as exc:      # noqa: BLE001
            log.warning("schema check failed for account %s: %s",
                        aid, str(exc)[:160])


def _ledger_for(op: Operator) -> str | None:
    """The in-context account's ledger, or None if it has none yet.

    None means "this account has no migration data", NOT "use the shared
    control-plane database" -- falling back to that is exactly how these
    pages came to show another tenant's users. A brand-new signup has no
    ledger file at all, and ro() cannot open a missing file read-only, so
    without this check the Users and Failures pages 500 for every account
    on the day it is created.
    """
    path = _account_db_path(_account_in_context(op))
    return path if path and os.path.isfile(path) else None


def _account_in_context(op: Operator) -> int | None:
    """Which migration a sidebar page is about.

    The rule lives in account_context so webui.py answers it the same way
    -- Mission Control renders this server's user list under that server's
    header, and when the two disagree the page shows two tenants at once.
    """
    return account_context.in_context(op.account_id, op.is_superadmin, op.chosen)


SUPERVISOR_POLL_SEC = int(os.getenv("JOB_SUPERVISOR_POLL_SEC", "120"))


def _account_db_path(account_id: int | None) -> str | None:
    """Where an account's ledger lives, for the supervisor to read."""
    return account_context.db_path(account_id)


async def _supervise_jobs() -> None:
    """Watch admitted jobs for one that has stopped making progress.

    A deadlocked process neither finishes nor dies: it holds its slot,
    keeps its users marked RUNNING, and reports nothing. Live, a delta
    wedged on the logging lock and stayed wedged until a person went
    looking with py-spy and killed it by hand -- nothing in the tool would
    ever have noticed. See job_supervisor for why it takes two signals.
    """
    sup = job_supervisor.Supervisor(db_path_for=_account_db_path)
    while True:
        try:
            await asyncio.sleep(SUPERVISOR_POLL_SEC)
            killed = await _off_loop(sup.check_once)
            for k in killed or []:
                log.error("ended wedged %s for account %s after %.0fs with no "
                          "progress", k["job_name"], k["account_id"],
                          k["silent_for"])
                try:
                    import run_watch
                    title = f"{k['job_name']} was stalled for {k['silent_for']:.0f}s and was ended"
                    run_watch.open_incident(
                        kind="stalled", title=title, severity="error", account_id=k["account_id"],
                        job_name=k["job_name"], fingerprint=f"stalled:{k['account_id']}:{k['job_name']}",
                        summary=(f"The supervisor found `{k['job_name']}` making no progress (no ledger "
                                 f"write, no output, no CPU) for {k['silent_for']:.0f}s and ended it. "
                                 "A wedged process holds its slot forever, so this is worth understanding, "
                                 "not just re-running."),
                        brief_text=run_watch.write_brief(
                            incident_id=None, title=title, account_id=k["account_id"],
                            job_name=k["job_name"], kind="stalled", severity="error", report=None,
                            summary="The supervisor ended a run that had stopped making progress.",
                            transcript=_watch_transcript(k["account_id"], k["job_name"])))
                except Exception as exc:      # noqa: BLE001
                    log.warning("could not record the stall as an incident: %s", exc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:      # noqa: BLE001 - must outlive any error
            log.warning("job supervisor pass failed: %s", exc)


async def lifespan(_: FastAPI):
    """Apply control-plane migrations, then start the single ledger tailer.

    Lifespan rather than the deprecated `@app.on_event`, and the tailer is
    cancelled on shutdown so a reload does not leave orphaned tasks
    broadcasting to sockets that are already gone.
    """
    # asyncio's default executor is sized min(32, cpu_count + 4) -- six
    # threads on this 2-core VPS -- and _off_loop hands it every blocking
    # read in the process. That sizing assumes CPU-bound work. This work is
    # not: it is sqlite reads, and _SingleFlightCache waiters that PARK a
    # thread for the whole of someone else's query. So a couple of slow
    # reads took the pool, and calls as cheap as /api/v2/auth/me queued
    # behind them -- pages rendered nothing but the nav, intermittently,
    # with a single pending request and nothing failing to explain it.
    #
    # Sized from what actually holds a thread, not from core count: a
    # browser opens 6 connections per host, several operators or tabs may
    # be watching one migration, and the tailer, job supervisor and
    # lifespan work need headroom that is never starved by page load.
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(
        max_workers=BROWSER_CONNS_PER_HOST * CONCURRENT_WATCHERS + BACKGROUND_THREADS,
        thread_name_prefix="offloop"))

    await _off_loop(cpdb.apply_migrations)
    # A Repair is a thread in this process, so none can still be running now: one the
    # last process left unfinished was cut off by its restart. Said so, or Migration
    # detail read "Repair is running" for ever and every deploy refused over it.
    await _off_loop(_close_orphaned_repairs)
    # Idempotent: only inserts account id=1 the very first time this ever
    # runs against a given migration.db. Must come after apply_migrations,
    # not before -- it writes into tables that migration just created.
    await _off_loop(accounts_auth.bootstrap_legacy_account)
    # Owed by a job that finished just before the last process died, before this one owes its own (lesson 129).
    await _off_loop(_start_owed_follow_ons)
    # Before the orphan sweep below, which would free a finished job's slot and forget its follow-ons.
    await _off_loop(_reattach_follow_ons)
    await _off_loop(_reconcile_active_jobs)
    await _off_loop(_reconcile_inventory_scans)
    await _off_loop(_reconcile_full_setup_state)
    await _off_loop(_ensure_account_schemas)
    task = asyncio.create_task(_tailer())
    watchdog = asyncio.create_task(_supervise_jobs())
    observer = asyncio.create_task(_watch_runs())
    mirrors = asyncio.create_task(_mirror_loop())
    ends = asyncio.create_task(_lifecycle_loop())
    owed = asyncio.create_task(_owed_grants_loop())
    scheduled = asyncio.create_task(_scheduled_runs_loop())
    housekeep = asyncio.create_task(_housekeeping_loop())
    try:
        import job_queue
        job_queue.scrub_secrets()      # passwords stored in queued payloads before they were stripped
    except Exception:                  # noqa: BLE001 - a scrub that fails must not stop the API
        log.warning("could not scrub secrets from the job queue", exc_info=True)
    oversee = asyncio.create_task(_oversight_loop())
    dms_retry = asyncio.create_task(_dms_retry_loop())
    guard = asyncio.create_task(_source_guard_loop())
    guard_fast = asyncio.create_task(_source_guard_fast_loop())
    cap_schedule_task = asyncio.create_task(_cap_schedule_loop())
    verification_repairs_task = asyncio.create_task(_verification_repair_loop())
    try:
        yield
    finally:
        verification_repairs_task.cancel()
        housekeep.cancel()
        oversee.cancel()
        dms_retry.cancel()
        guard.cancel()
        guard_fast.cancel()
        cap_schedule_task.cancel()
        task.cancel()
        watchdog.cancel()
        observer.cancel()
        mirrors.cancel()
        ends.cancel()
        owed.cancel()
        scheduled.cancel()


app = FastAPI(title="Migration Command Center", version="1.0", lifespan=lifespan)

# The browser loads the SPA from webui.py's origin (port 8080) and this
# server answers on a different port (8090) -- different port means
# different origin as far as CORS is concerned, even when both are
# tunnelled to the same "localhost". Without this, every fetch from the
# dashboard to the control plane fails preflight before RBAC ever sees it.
# Restricted to localhost/127.0.0.1 on any port: this server binds
# 127.0.0.1 only (see main() below), so nothing further away can reach it
# regardless of what this list allows.
#
# allow_credentials=True (was False): the bp_session cookie that carries a
# signed-in account has to ride along on the cross-origin fetch from
# webui.py's origin (8080) to this one (8090), and browsers refuse to send
# cookies cross-origin at all unless the server opts in here. Starlette
# only allows this together with a specific origin, never "*" -- which
# `allow_origin_regex` already gives us by reflecting the one matched
# origin, so nothing about the actual access boundary changes.
#
# The public domain (see the Caddyfile) proxies both servers under one
# origin, so browser fetches from it are same-origin and never hit CORS at
# all in normal use -- this entry is defense in depth for anything that
# ever calls api_server.py directly (a tunnel to 8090, testing) rather than
# through the proxy.
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=(r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$"
                        r"|^https://everything\.nishantbohara\.com\.np$"),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _envelope(event_type: str, data: Any) -> dict:
    return {"type": event_type, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                    time.gmtime()), "data": data}


# Derived, not picked: these are the things that hold an executor thread.
BROWSER_CONNS_PER_HOST = 6      # what one tab can have in flight at once
CONCURRENT_WATCHERS = 4         # tabs/operators watching one migration
BACKGROUND_THREADS = 8          # tailer, supervisor, lifespan, headroom


async def _off_loop(fn, *a, **kw):
    """Run a blocking call in the default threadpool. Rule 4."""
    return await asyncio.get_running_loop().run_in_executor(None, lambda: fn(*a, **kw))


# ======================================================================
# The single tailer. Rule 3.
# ======================================================================
_last_snapshot: dict = {}

# The ticker's share of a core while someone watches a migration that is moving.
# user_progress groups the whole audit_log -- 251 ms at 1.46M rows, measured on the box
# (2026-10-10) -- so one read a second held a quarter of a core for as long as a tab was
# open, and went on reading every second after the migration had finished. Now a read
# waits for the ledger to change, and for its own cost over this share to pass.
TAIL_CPU_SHARE = float(os.getenv("TAIL_CPU_SHARE", "0.10"))
_tail_seen: dict = {}          # account -> {"stamp", "at", "cost", "users"}


async def _tail_progress(account_id: int) -> list | None:
    """That account's per-user progress: the last read while its ledger is unchanged,
    or while the last read is too recent for what it cost; otherwise a fresh one. None
    when it has no ledger yet."""
    path = _account_db_path(account_id)
    if not path or not os.path.isfile(path):
        return None
    stamp = cpdb.ledger_stamp(path)          # before the read: a write during it shows next tick
    seen = _tail_seen.get(account_id)
    if seen is None or (seen["stamp"] != stamp
                        and time.monotonic() - seen["at"] >= seen["cost"] / TAIL_CPU_SHARE):
        t0 = time.monotonic()
        users = await _off_loop(cpdb.user_progress, path)
        seen = _tail_seen[account_id] = {"stamp": stamp, "at": t0,
                                          "cost": time.monotonic() - t0, "users": users}
    return seen["users"]


async def _tailer() -> None:
    global _last_snapshot
    while True:
        try:
            # Poll-driven queue dispatch, on top of _start_admitted's own
            # release hook. That hook only fires for jobs THIS process
            # started, and a slot freed by webui.py's Job is freed in a
            # different process with no in-process signal here -- so a
            # queued migration would otherwise wait on an idle box until
            # something else happened to finish here.
            #
            # Here rather than on /api/v2/active-jobs, the other thing that
            # runs regularly: dispatch_one reaps dead admission rows, and
            # list_active is deliberately a read that does not delete (see
            # is_live). Reaping from inside a GET broke exactly the test
            # that guards that.
            await _off_loop(job_queue.dispatch_one, _queue_starter,
                            job_queue.RUNNER_API)
            # One payload per watching tenant. Built from that account's own
            # ledger and delivered only to its own sockets -- the previous
            # single frame carried one account's per-user progress to every
            # browser connected to this control plane. Nobody watching: nothing to build.
            watching = await HUB.accounts()
            if watching:
                nodes = await _off_loop(cpdb.fleet)
                public = await _off_loop(cpdb.open_public_shares, "target")
            for account_id in watching:
                progress = await _tail_progress(account_id)
                if progress is None:
                    continue          # nothing migrated yet for this tenant
                snap = {"users": progress, "nodes": nodes,
                        "publicShares": len(public)}
                # Diff per tenant. An idle migration otherwise pushes an
                # identical frame every second to that browser forever.
                if snap != _last_snapshot.get(account_id):
                    await HUB.broadcast(_envelope("JOB_PROGRESS", snap),
                                        account_id)
                    prev = (_last_snapshot.get(account_id) or {}).get(
                        "publicShares", 0)
                    if public and len(public) > prev:
                        await HUB.broadcast(_envelope("CRITICAL_ALERT", {
                            "kind": "PUBLIC_SHARE_DETECTED",
                            "count": len(public),
                            "sample": public[:5],
                            "message": (f"{len(public)} file(s) are publicly "
                                        f"shared on the target tenant"),
                        }), account_id)
                    _last_snapshot[account_id] = snap
        except Exception as exc:  # noqa: BLE001 - the tailer must never die
            await HUB.broadcast(_envelope("TAILER_ERROR", {"error": str(exc)[:300]}))
        await asyncio.sleep(TAIL_INTERVAL_S)


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket,
                      op: Operator = Depends(operator)) -> None:
    # The snapshot below carries user progress, fleet state and share counts
    # for whoever is connected. Unauthenticated, anyone who could reach the
    # host received live migration data by opening a socket.
    #
    # close() rather than HTTPException: the handshake is already in
    # progress by the time a dependency runs, so raising here would surface
    # as an opaque failure instead of a policy violation. 1008 is the
    # protocol's own "policy violation".
    """Live push for the dashboard: a signed-in operator's socket gets a snapshot of their account (user progress, fleet, shares), then each change as it happens."""
    if op.account_id is None:
        await ws.close(code=1008)
        return
    # Both the ledger and the delivery key come from the same account, or a
    # superadmin's socket is keyed to their own tenant while its snapshot
    # shows the migration in context -- and the tailer's later frames would
    # then never match what the page first rendered.
    _ws_account = _account_in_context(op)
    _ws_ledger = _ledger_for(op)
    await HUB.join(ws, _ws_account)
    try:
        # Snapshot on connect, so a client that joins mid-run is immediately
        # correct instead of blank until the next change.
        await ws.send_text(json.dumps(_envelope("SNAPSHOT", {
            "users": (await _off_loop(cpdb.user_progress, _ws_ledger)
                      if _ws_ledger else []),
            "nodes": await _off_loop(cpdb.fleet),
            "publicShares": len(await _off_loop(cpdb.open_public_shares, "target")),
        }), default=str))
        while True:
            await ws.receive_text()   # client keepalive; server is push-only
    except WebSocketDisconnect:
        await HUB.leave(ws)
    except Exception:  # noqa: BLE001
        await HUB.leave(ws)


# ======================================================================
# SaaS accounts -- signup, login, logout, whoami.
#
# Deliberately not a WriteAction/_gated() endpoint: that pattern is for an
# already-identified operator acting on migration data (reason codes,
# audit rows keyed to an actor who already exists). Signing up IS how an
# actor starts existing, so there is nothing to attribute it to yet.
# ======================================================================
class SignupRequest(BaseModel):
    email: str = Field(min_length=3)
    password: str = Field(min_length=8, exclude=True)
    name: str = Field(min_length=2)
    plan: str = "trial"


class LoginRequest(BaseModel):
    email: str = Field(min_length=3)
    password: str = Field(min_length=1, exclude=True)


# Env-gated, not hardcoded: this same process still runs two genuinely
# different ways -- a bare `python3 api_server.py` for local/tunnel-only
# testing (plain HTTP the whole way, where a Secure cookie would just never
# be sent at all), and systemd's bitport-api.service in front of Caddy's
# real HTTPS (see the Caddyfile and systemd/README.md), which sets this.
# Defaults to the old, tunnel-safe False rather than guessing from the
# request -- Caddy talks to this process over plain HTTP internally either
# way, so nothing about the connection *to* this process reveals which
# case it is.
_COOKIE_SECURE = os.getenv("BITPORT_COOKIE_SECURE", "") == "1"


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE, token, httponly=True, samesite="lax",
        max_age=accounts_auth.SESSION_LIFETIME_S, secure=_COOKIE_SECURE,
    )


def _signup_open() -> bool:
    """Whether this install still accepts self-service signups.

    Closed by default once an account exists. Signing up mints a SESSION
    directly, so an open form is not merely a way to create a row -- it is a
    way in, bypassing the sign-in check below entirely, second factor and
    all. On an install meant to admit one operator that is the widest door
    in the building.

    Zero accounts still works, or a fresh box could never create its first.
    BITPORT_SIGNUP_OPEN=1 re-opens it for a deployment actually selling
    self-service accounts (and for the test suite, which builds its fixtures
    through this endpoint).
    """
    if os.getenv("BITPORT_SIGNUP_OPEN", "").strip().lower() in ("1", "true", "yes"):
        return True
    return not accounts_auth.count_accounts()


import api_routes_accounts  # noqa: E402,F401 -- registers its routes here, in the original order
from api_routes_accounts import (
    auth_signup,  # noqa: F401
    auth_login,  # noqa: F401
    auth_logout,  # noqa: F401
    auth_me,  # noqa: F401
)  # noqa: E402


# ======================================================================
# Admin -- superadmin only, touches *other* accounts. See
# require_superadmin()'s docstring for why this needs a stronger check
# than require_admin (which every signed-in client already passes for
# their own data).
# ======================================================================
class SetSubscription(WriteAction):
    active: bool


class SetSeedEnabled(WriteAction):
    enabled: bool


class CreateAccount(WriteAction):
    email: str = Field(min_length=3)
    password: str = Field(min_length=8, exclude=True)     # never in the audit log
    name: str = Field(min_length=2)
    plan: str = "trial"


class ApproveComplete(WriteAction):
    account_id: int | None = None


def _project_creation_owed(account_id: int | None) -> list[dict]:
    """Sides whose project creation setup turned on and nobody has turned off yet, each
    saying whether Bitport can do it alone (an admin login kept for that domain)."""
    import admin_secrets
    import project_creation
    if account_id is None:
        return []
    out = []
    for p in project_creation.pending(account_id):
        email, password = admin_secrets.teardown_login(account_id, p["side"])
        kept = bool(password) and email.rsplit("@", 1)[-1].lower() == (p.get("domain") or "").lower()
        out.append({**p, "unattended": kept})
    return out


def _restore_project_creation(account_id: int, side: str, password: str,
                              setting: str = "project_creation") -> str | None:
    """Start `project_creation.py off` for one setting on one side. None when started,
    else why not."""
    import admin_secrets
    owed = next((p for p in _project_creation_owed(account_id)
                 if p["side"] == side and p["setting"] == setting), None)
    if owed is None:
        return f"nothing owed on the {side}: setup did not turn {setting.replace('_', ' ')} on"
    email, kept = admin_secrets.teardown_login(account_id, side)
    if not password:
        if not owed["unattended"]:
            return f"no admin login is kept for {owed['domain']}: enter its password"
        password = kept
    email = owed.get("admin") or email
    out = _full_setup_state_path(side, account_id).replace(f"full-setup-{side}.json",
                                                           f"{setting}-{side}.log")
    env = dict(os.environ, DWD_EMAIL=email, DWD_PASSWORD=password)
    with open(out, "ab") as fh:
        subprocess.Popen([sys.executable, "project_creation.py", "off", "--account",
                          str(account_id), "--side", side, "--setting", setting], cwd=HERE, stdout=fh,
                         stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env,
                         start_new_session=True)
    return None


class RestoreProjectCreation(WriteAction):
    account_id: int | None = None
    side: Literal["source", "target"]
    setting: Literal["project_creation", "drive_sdk"] = "project_creation"
    # exclude=True: never into the audit log. Used once, never stored.
    admin_password: str = Field(default="", exclude=True)


class ExactCopy(WriteAction):
    account_id: int | None = None
    on: bool


class SetPairLimit(WriteAction):
    limit: int = Field(ge=1, le=1000)


class OpenMigration(WriteAction):
    name: str = Field(default="", max_length=120)


class DeleteAccount(WriteAction):
    confirm_email: str


# Jobs that only read a ledger; anything else may rewrite a user's markers under us.
_READ_ONLY_JOBS = frozenset({"verify-tenant", "user-tally", "tally", "discover"})


def _ledger_writer_running(account_id: int | None) -> list[str]:
    return [j["job_name"] for j in job_admission.list_active()
            if j.get("account_id") == account_id and j.get("job_name") not in _READ_ONLY_JOBS]


class ForgetCeiling(WriteAction):
    tenant: str


class ReopenUser(WriteAction):
    account_id: int | None = None
    source_email: str
    # [] reopens the whole user: status back to PENDING, every marker cleared.
    services: list[str] = []


import api_routes_admin  # noqa: E402,F401 -- registers its routes here, in the original order
from api_routes_admin import (
    admin_list_accounts,  # noqa: F401
    admin_create_account,  # noqa: F401
    gcloud_identities,  # noqa: F401
    approve_migration_complete,  # noqa: F401
    project_creation_restore,  # noqa: F401
    exact_copy_view,  # noqa: F401
    exact_copy_set,  # noqa: F401
    lifecycle_view,  # noqa: F401
    lifecycle_undo,  # noqa: F401
    admin_set_subscription,  # noqa: F401
    admin_set_seed_enabled,  # noqa: F401
    admin_set_pair_limit,  # noqa: F401
    open_migration,  # noqa: F401
    admin_delete_account,  # noqa: F401
    rate_ceilings,  # noqa: F401
    forget_rate_ceiling,  # noqa: F401
    reopen_user_services,  # noqa: F401
)  # noqa: E402


# ======================================================================
# Read endpoints
# ======================================================================


import api_routes_read  # noqa: E402,F401 -- registers its routes here, in the original order
from api_routes_read import (
    get_fleet,  # noqa: F401
    get_active_jobs,  # noqa: F401
    simple_status_json,  # noqa: F401
    simple_status_page,  # noqa: F401
    get_users,  # noqa: F401
    get_failures,  # noqa: F401
    get_forensics,  # noqa: F401
    get_public_shares,  # noqa: F401
    get_actions,  # noqa: F401
    whoami,  # noqa: F401
)  # noqa: E402


# ======================================================================
# Write endpoints -- all four go through the same gate.
# ======================================================================
async def _gated(op: Operator, action: str, body: WriteAction,
                 target: str | None, fn,
                 *, extra_check: Callable[[Operator], None] | None = None) -> JSONResponse:
    """
    RBAC -> log intent -> execute -> patch outcome.

    `fn` runs off-loop and returns (ok, detail). A refusal is logged too:
    "who tried to do the dangerous thing" is as interesting as who did it.

    extra_check, when given, runs alongside require_admin/
    require_active_subscription inside the same try -- a refusal from it
    (e.g. require_superadmin on the admin endpoints, which touch *other*
    accounts) gets the identical REFUSED audit-log treatment as every other
    gate here, rather than a second, differently-shaped rejection path.
    """
    try:
        require_admin(op)
        require_active_subscription(op)
        if extra_check is not None:
            extra_check(op)
    except HTTPException as exc:
        try:
            aid = await _off_loop(cpdb.begin_action, op.name, op.role, action,
                                  body.reason, target, body.model_dump(), None,
                                  op.account_id)
            await _off_loop(cpdb.finish_action, aid, "REFUSED", exc.detail)
        except ValueError:
            pass   # no reason given AND not admin -- nothing worth logging
        raise

    action_id = await _off_loop(cpdb.begin_action, op.name, op.role, action,
                                body.reason, target, body.model_dump(), None,
                                op.account_id)
    try:
        ok, detail = await _off_loop(fn)
    except Exception as exc:  # noqa: BLE001
        await _off_loop(cpdb.finish_action, action_id, "FAILED", str(exc)[:2000])
        await HUB.broadcast(_envelope("ACTION_COMPLETE", {
            "actionId": action_id, "action": action, "outcome": "FAILED",
            "actor": op.name}))
        raise HTTPException(500, str(exc)[:500])

    await _off_loop(cpdb.finish_action, action_id, "OK" if ok else "FAILED", detail)
    await HUB.broadcast(_envelope("ACTION_COMPLETE", {
        "actionId": action_id, "action": action, "outcome": "OK" if ok else "FAILED",
        "actor": op.name, "reason": body.reason, "detail": detail[:300]}))
    return JSONResponse({"ok": ok, "actionId": action_id, "detail": detail})


def _child_output(job_name: str, account_id: int | None):
    """A file for a launched process's stdout/stderr.

    NEVER subprocess.PIPE. Both launchers used it with nobody reading the
    other end, and a pipe holds about 64KB: once a run had written that
    much, the next log call blocked inside StreamHandler.emit while holding
    the logging module's handler lock, and every other thread piled up
    behind it. Live, a delta stopped dead after six minutes with 23 of its
    31 threads parked on that lock, no CPU, and 271 abandoned sockets --
    the ledger's last write was the moment the buffer filled. It looked
    exactly like a hung network call and was nothing of the kind.

    One file per run (webui.start_run_log), so a re-run does not erase the evidence of the
    run before it and a log holds one run.
    """
    # webui.job_log_path owns the layout, and the Logs page reads the files
    # it names. A second copy of the same convention here would drift, and
    # the transcript would quietly stop being visible in the UI.
    from webui import start_run_log
    path = start_run_log(account_id, job_name)     # this run's own file; <job>.log points at it
    fh = open(path, "ab", buffering=0)
    # Where this run begins: the Jobs page's log shows only what follows the newest one
    # (live, a migrate card's log opened on the previous day's run).
    fh.write(f"=== run started {_dt.datetime.now(_dt.timezone.utc):%Y-%m-%dT%H:%M:%SZ}: "
             f"{job_name} ===\n".encode())
    try:
        version = open(os.path.join(HERE, 'DEPLOYED_COMMIT'), encoding='utf-8').read().strip()
    except OSError:
        version = 'unknown'
    fh.write((json.dumps({'bitport_event': 1, 'kind': 'run_started', 'version': version,
        'run_id': _dt.datetime.now(_dt.timezone.utc).isoformat(), 'operation': job_name})+'\n').encode())
    return fh


def _spawn(argv: list[str], env: dict[str, str] | None = None) -> tuple[bool, str]:
    """Detached subprocess. Rule 1 -- engines never run in this loop.

    env=None means "inherit this process's own environment unchanged" --
    Popen's own default, and exactly today's behaviour for every caller
    that has no account to scope to.
    """
    out = _child_output(os.path.basename(argv[1] if len(argv) > 1 else "job"),
                        None)
    try:
        proc = subprocess.Popen(argv, cwd=HERE, stdout=out,
                                stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, env=job_admission.with_tuning(env))
    finally:
        # The child has its own descriptor now; ours would otherwise leak.
        out.close()
    return True, f"started pid {proc.pid}: {' '.join(argv[1:4])}"


def _run_admitted(argv: list[str], account_id: int | None, job_name: str,
                  env: dict[str, str] | None = None,
                  then: str | list[str] | None = None) -> tuple[bool, str]:
    """Like _spawn, but resource-aware -- for migrate_start and
    full_setup_start only (see job_admission.py's module docstring for why
    just these two, not every _spawn caller).

    Admits against job_admission's cross-account cap before launching.
    _spawn's detached, fire-and-forget shape never learns when its process
    exits, so nothing would otherwise free the slot just reserved -- a
    background thread here waits on it and releases the moment it does.

    A full box no longer refuses -- it queues, and returns ok with a
    position. The (ok, detail) contract every other _gated() fn returns is
    unchanged, so this needed no change in _gated() itself; what changed is
    that "capacity is full, try again shortly" is now something the system
    does rather than something the client is asked to do.
    """
    admitted, msg = job_admission.try_admit(account_id, job_name)
    if not admitted and msg.startswith(job_admission.ALREADY_RUNNING):
        return False, "Not started: " + msg[len(job_admission.ALREADY_RUNNING):]
    if msg.startswith(job_admission.FINISHED):
        return False, "Not started: " + msg
    if not admitted:
        # Queued, not refused. A client whose migration came back "capacity
        # is full -- try again shortly" was being asked to poll a page that
        # showed nothing running, because the job filling the box belonged
        # to a different account. Returning ok here is honest: the request
        # was accepted, it just has not begun.
        try:
            row = job_queue.enqueue(
                account_id, job_name,
                {"argv": list(argv), "env": _env_overlay(env), "cwd": HERE,
                 **({"then": then} if then else {})},
                reason=msg, runner=job_queue.RUNNER_API)
        except job_queue.QueueFull as exc:
            return False, str(exc)
        return True, (f"the box is busy -- queued at position "
                      f"{row['position']}; it will start on its own")
    # `then` only when there is one, so every caller that has none calls exactly as it always did.
    return (_start_admitted(argv, account_id, job_name, env, then) if then
            else _start_admitted(argv, account_id, job_name, env))


def _env_overlay(env: dict[str, str] | None) -> dict:
    """Only what this env changes about our own.

    Storing the full os.environ copy these callers build would put the
    server's whole environment in the control-plane table AND pin the
    queued job to the environment of the process that queued it -- one
    deploy later, that is the stale one.
    """
    if not env:
        return {}
    return {k: v for k, v in env.items() if os.environ.get(k) != v}


def _queue_starter(account_id: int | None, job_name: str,
                   payload: dict) -> tuple[bool, str]:
    """Start a job dispatch_one has already taken the slot for.

    No release on failure: dispatch_one owns the slot it took and frees it
    itself, and releasing here too would free the NEXT job's slot.
    """
    env = dict(os.environ, **payload.get("env", {})) or None
    then = payload.get("then")
    return (_start_admitted(list(payload["argv"]), account_id, job_name, env, then) if then
            else _start_admitted(list(payload["argv"]), account_id, job_name, env))


RESUMABLE_EXIT = 3                    # main.EXIT_PAUSED: the memory watchdog paused the run
RESUMABLE_JOBS = ("migrate", "delta")
RESUME_MAX = 3                        # per launch: a run that keeps running out stops for a person
RESUME_WAIT_SEC = 1800                # for memory to calm down, and for the slot
RESUME_POLL_SEC = 30
RESUME_CALM_READINGS = 3


def _resume_after_memory_pause(argv, account_id, job_name, env, then, pid, started) -> None:
    """Resume a migrate/delta the memory watchdog paused: the same command, one process
    and half the user workers, once memory has been calm for a few readings and the slot
    is free. Bounded (RESUME_MAX per launch, counted in the child's environment) and
    audited. Never after a person's Stop: a pause the operator also asked for stays put."""
    import run_watch
    from resources import cached_probe, pressure_severe
    env = dict(env or os.environ)
    attempt = int(env.get("BITPORT_RESUME_ATTEMPT", "0") or 0) + 1
    try:
        if run_watch.stopped_by(pid, started):
            log.info("%s for account %s paused and was stopped by a person: not resumed", job_name, account_id)
            return
    except Exception:      # noqa: BLE001 - unknown: do not resume over a possible Stop
        return
    if attempt > RESUME_MAX:
        log.warning("%s for account %s paused for memory %d times: left for a person", job_name, account_id, RESUME_MAX)
        return
    try:
        workers = int(env.get("USER_WORKERS") or 0)
    except ValueError:
        workers = 0
    env.update(MIGRATE_PROCESSES="1", USER_WORKERS=str(max(1, workers // 2) if workers else 2),
               BITPORT_RESUME_ATTEMPT=str(attempt))
    deadline, calm = time.time() + RESUME_WAIT_SEC, 0
    while time.time() < deadline:
        time.sleep(RESUME_POLL_SEC)
        try:
            calm = 0 if pressure_severe(cached_probe(ttl=0)) else calm + 1
        except Exception:      # noqa: BLE001
            calm = 0
        if calm < RESUME_CALM_READINGS:
            continue
        admitted, _ = job_admission.try_admit(account_id, job_name)
        if not admitted:
            continue                  # something else has the slot: keep waiting for it
        why = (f"resumed automatically after a memory pause (attempt {attempt} of {RESUME_MAX}): "
               f"one process, {env['USER_WORKERS']} user worker(s)")
        action = cpdb.begin_action("system", "system", f"{job_name}.auto-resume", why,
                                   str(account_id), {"argv": argv[1:]}, None, account_id)
        try:
            ok, detail = _start_admitted(argv, account_id, job_name, env, then)
        except Exception as exc:      # noqa: BLE001
            ok, detail = False, str(exc)
        if not ok:
            job_admission.release(account_id, job_name)
        cpdb.finish_action(action, "OK" if ok else "FAILED", detail)
        log.info("%s account %s: %s -- %s", job_name, account_id, why, detail)
        return
    log.warning("%s for account %s paused for memory and did not calm (or the slot stayed busy) "
                "within %ds: left for a person", job_name, account_id, RESUME_WAIT_SEC)


_EARLY_DMS: set = set()       # accounts whose DMS this run already started at the end of its mail pass
_PASS_LINE = re.compile(r"^PASS (\d+)/(\d+) pid=(\d+): (.*)$")


def _dms_at_mail_pass(account_id: int | None, proc, log_path: str, start_at: int) -> None:
    """Start the DMS the moment the run's mail pass ends, not after the passes and follow-ons that come after it
    (fableplan2 Phase 6; DMS_AT_MAIL_PASS=1). The pass that follows mail prints its own PASS marker, carrying this
    run's pid, and that line is the mail pass's end. The DMS's own decision still holds back every user whose mail
    did not end clean (dms_handoff), so starting early never carries link mail unrewritten. Started here, the
    exit follow-on does not start it again."""
    seen_mail = False
    pos = start_at
    while proc.poll() is None:
        try:
            with open(log_path, encoding="utf-8", errors="replace") as fh:
                fh.seek(pos)
                chunk = fh.read()
                pos = fh.tell()
        except OSError:
            chunk = ""
        for line in chunk.splitlines():
            m = _PASS_LINE.match(line.strip())
            if not m or int(m.group(3)) != proc.pid:
                continue
            passes = set(m.group(4).split(","))
            if "gmail" in passes:
                seen_mail = True
            elif seen_mail:
                ok, detail = _start_dms(account_id, require_clean=True,
                                        why="started automatically when the split run's mail pass ended")
                if ok:
                    _EARLY_DMS.add(account_id)
                log.info("DMS at the end of the mail pass for account %s: %s", account_id, detail)
                return
        time.sleep(15)


def _start_admitted(argv: list[str], account_id: int | None, job_name: str,
                    env: dict[str, str] | None = None,
                    then: str | list[str] | None = None) -> tuple[bool, str]:
    """Spawn into a slot admission has already granted. `then` names what to do once it
    has exited cleanly (see _follow_on) -- one kind, or several, run in the order given;
    it travels with a queued job so a job that waited for a slot still does it."""
    import account_isolation
    why = account_isolation.refusal(account_id, env)
    if why:
        return False, why
    followups = _job_follow_ons(job_name, argv, then)
    out = _child_output(job_name, account_id)
    if job_name == "migrate" and followups:
        # Told to the run so its record lists the follow-ons as PENDING even if this process dies first.
        import run_phases
        kinds = [run_phases.follow_on_name(k) for k in followups]
        env = {**(env if env is not None else os.environ), "RUN_FOLLOW_ONS": ",".join(k for k in kinds if k)}
    if job_name in _PHASE_OF_JOB:
        _note_phase(account_id, _PHASE_OF_JOB[job_name], "RUNNING")
    log_path = getattr(out, "name", None)
    try:
        log_start = out.tell()
    except (OSError, AttributeError):
        log_start = 0
    try:
        proc = subprocess.Popen(argv, cwd=HERE, stdout=out,
                                stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, env=job_admission.with_tuning(env))
    finally:
        out.close()
    if (job_name == "migrate" and "dms" in followups
            and isinstance(log_path, str) and os.getenv("DMS_AT_MAIL_PASS", "0").lower() in ("1", "true", "yes")):
        threading.Thread(target=_dms_at_mail_pass, args=(account_id, proc, log_path, log_start),
                         name=f"dms-at-mail-pass-{account_id}", daemon=True).start()
    # Record the pid so the slot can be verified by something other than this
    # thread. try_admit runs before Popen and has no pid to store, and this
    # waiter dies whenever the server restarts -- a deploy mid-run left a
    # finished delta holding the slot forever, disabling Repair and refusing
    # the next launch for capacity with nothing actually running.
    # argv too, not just the pid: the supervisor can kill a wedged run, and
    # without the command that started it nothing can put it back. The API
    # process that knew the argv is usually long restarted by the time a
    # stall is noticed.
    admitted_at = job_admission.record_launch(account_id, job_name, proc.pid, argv, HERE,
                                             then=followups or None)
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def _wait_then_release() -> None:
        proc.wait()
        # getattr, not proc.returncode: a real Popen always has it after wait(), but a test
        # double standing in for one is not obliged to. A fake missing it should read
        # as "unknown", not crash a daemon thread.
        rc = getattr(proc, "returncode", None)
        # The one place an API-launched job's real exit code is known. Recorded
        # before the slot is released, so the watcher never sees "gone" without
        # the code. (After a restart of this process the waiter is gone too,
        # and the watcher records the exit as not observed rather than guessing.)
        try:
            import run_watch
            run_watch.record_finished(account_id, job_name, rc, proc.pid, started_at=admitted_at or started, argv=argv)
        except Exception as exc:      # noqa: BLE001 - recording must never block the release
            print(f"could not record the exit of {job_name!r}: {exc}", flush=True)
        owed = _owe(account_id, job_name, followups) if rc == 0 and followups else []
        job_admission.release(account_id, job_name)
        if job_name in _PHASE_OF_JOB:
            _note_phase(account_id, _PHASE_OF_JOB[job_name], "DONE" if rc == 0 else
                        "STOPPED" if rc in (-2, -9, -15) else "FAILED", f"exit {rc}")
        # A verification-triggered repair/recheck must get its chance to act
        # before the just-freed slot is handed to the next queued tenant job.
        # Other follow-ons keep the longstanding dispatch-first behavior.
        verify_repair_first = bool(rc == 0 and any(
            isinstance(kind, str) and kind.startswith("verify-repair:")
            for kind in followups))
        if verify_repair_first:
            _run_follow_ons(account_id, job_name, followups, owed)
        # The slot is free for exactly one instant that anything notices;
        # hand it to whoever is waiting before something else takes it.
        try:
            job_queue.dispatch_one(_queue_starter, job_queue.RUNNER_API)
        except Exception as exc:      # noqa: BLE001 - never wedge the waiter
            print(f"queue dispatch after {job_name!r} failed: {exc}", flush=True)
        # A memory pause (the watchdog's own exit, 3) used to wait for a person to press
        # the button again -- with the same concurrency that ran out of memory. Resumed
        # here once memory is calm, smaller; never after a person's Stop.
        if rc == RESUMABLE_EXIT and job_name in RESUMABLE_JOBS:
            threading.Thread(target=_resume_after_memory_pause, name=f"resume-{job_name}-{account_id}",
                             args=(argv, account_id, job_name, env, followups, proc.pid, started),
                             daemon=True).start()
        if followups and rc not in (0, RESUMABLE_EXIT, -2, -9, -15, None):
            # A person's Stop and a memory pause are deliberate; any other exit drops the follow-ons, and that used
            # to be silent: a check-only DMS exited 2 on two late emails and the verify after it was found missing
            # 3 h later (lesson 16).
            try:
                import run_watch
                # A run that never began has its own alarm, and the next one brings its own follow-ons.
                if not run_watch.not_ready(rc, _watch_transcript(account_id, job_name)):
                    run_watch.open_incident(
                        kind="follow_on_skipped", title=f"{job_name} exited {rc}: {', '.join(map(str, followups))} not started",
                        summary=f"{job_name} (pid {proc.pid}) exited {rc}, so its follow-ons did not start: "
                                f"{', '.join(map(str, followups))}. Fix what failed, then start them from the UI.",
                        account_id=account_id, job_name=job_name,
                        fingerprint=f"follow_on_skipped:{account_id}:{job_name}", severity="warn")
            except Exception as exc:      # noqa: BLE001 - never wedge the waiter
                print(f"could not record the skipped follow-ons of {job_name!r}: {exc}", flush=True)
        if rc == 0 and not verify_repair_first:
            _run_follow_ons(account_id, job_name, followups, owed)
    threading.Thread(target=_wait_then_release, daemon=True).start()
    return True, f"started pid {proc.pid}: {' '.join(argv[1:4])}"


def _resolve_account(body, op: Operator) -> int | None:
    """Which account a write acts on, and whether this caller may.

    A superadmin pressing a button on somebody else's page otherwise acts
    on an empty account of their own and reports success, leaving the
    migration on screen untouched. Written out by hand at each site until
    there were three of them.
    """
    account_id = getattr(body, "account_id", None)
    account_id = account_id if account_id is not None else op.account_id
    _require_account_access(account_id, op)
    return account_id


def _require_account_access(account_id: int | None, op: Operator) -> None:
    """May this caller act on, or read, that account's migration?

    The path-parameter half of the same rule _resolve_account applies to a
    body. Six hand-written copies of these two lines existed before this.
    """
    login = getattr(op, "login_id", None)
    login = login if login is not None else op.account_id
    if not accounts_auth.may_open(login, op.is_superadmin, account_id):
        raise HTTPException(403, "that migration belongs to another account")


def _account_argv(account_id: int | None) -> list[str]:
    """main.py's own --account-id makes it construct Settings(account_id=...)
    itself and resolve its domains/keys/db_path from that account's
    tenant_configs row -- see config.py. Simpler and more robust than
    overlaying environment variables from out here: one source of truth
    (the DB row), read fresh by the process that actually needs it,
    instead of a snapshot taken at launch time. [] for the legacy/
    superadmin path -- main.py behaves exactly as it did before this
    argument existed."""
    return [] if account_id is None else ["--account-id", str(account_id)]


# main.py's PER_USER_SERVICES. Not imported: this process never loads the engines
# (they run in their own), and a test pins the two lists together.
_ALL_SERVICES = ("drive", "gmail", "calendar", "chat", "contacts", "tasks", "keep")


def _expand_all(services: list[str]) -> list[str]:
    """`all` as the engine reads it: every service, Chat only when MIGRATE_CHAT turns it on."""
    from config import chat_by_default
    return [s for s in _ALL_SERVICES if s != "chat" or chat_by_default()] \
        if "all" in services else list(services)


def _mail_plan(services: list[str], mail_mode: str, rewrite: bool = True) -> tuple[list[str], dict | None, bool]:
    """(services, env, ordered) for who moves the mail.

    ORDERED is decided for every mode, not only split: whenever links are being rewritten and
    the run has both Drive and something that carries Drive links (mail, calendar). A link in one
    mailbox names whoever owned the file, and one interleaved run reads mail before other users'
    Drive has migrated, leaving those links on the source tenant for good -- the message is then
    in the ledger and every later pass skips it. `rewrite` is whether the run will rewrite links
    (a split run always does; otherwise the account's REWRITE_DRIVE_LINKS): with it off, ordering
    would cost the run its interleaving and buy nothing.

    Split selects only mail whose mapped Drive links actually change. Unresolved
    source references block the handoff. Unchanged mail stays owed to DMS. Rewriting is forced ON:
    a config that had it off would insert the link mail unrewritten and leave the rest to DMS,
    which cannot rewrite anything.

    DMS must run AFTER this. Split delivery refuses an existing copy with
    unrewritten content; post-import reconciliation detects overlap, duplicate
    identities and label drift instead of trusting DMS completion counters.
    """
    wanted = _expand_all(services)
    env = None
    if mail_mode == "dms":
        # Excluding mail is the whole point: running both inserts every message
        # twice, and the ledger cannot see what Google moved internally.
        wanted = out = [s for s in wanted if s != "gmail"]
        # ...but not Gmail's settings (signatures, filters, vacation, forwarding): DMS moves none.
        env = {**os.environ, "GMAIL_SETTINGS_WITHOUT_MAIL": "true"}
    elif mail_mode == "split":
        env = {**os.environ, "REWRITE_DRIVE_LINKS": "true", "MAIL_ONLY_WITH_LINKS": "true"}
        rewrite, out = True, wanted
    else:
        out = list(services)
    return out, env, rewrite and "drive" in wanted and bool({"gmail", "calendar"} & set(wanted))


def _adminless(account_id: int | None) -> bool:
    """No administrator of the old Workspace: each person signed in for themselves (docs/tasks/adminless-route.md)."""
    from config import Settings  # noqa: F811
    return getattr(Settings(account_id=account_id), "source_auth", "key") == "user"


def _adminless_mail_mode(account_id: int, mode: str | None) -> str | None:
    """Adminless: Google's import (DMS) needs the source's admin, so every message goes by the engine."""
    return "engine" if _adminless(account_id) else mode


def _default_mail_mode(body: "StartMigration") -> str:
    """Full mail runs scan/rewrite link mail first, then hand off to DMS.

    A bounded sample must remain a bounded engine job. Counts are accounting,
    not a release of any outstanding full-verification findings.
    """
    wanted = set(_expand_all(body.services))
    # Without Drive in the run there is nothing to rewrite links against.
    if body.sample is not None or not {"gmail", "drive"} <= wanted:
        return "engine"
    # Always split: the operator's binding rule (10 Nov 2026) is split by default and never bulk mail
    # by the engine. The A/B winner used to set this, and its file is one for the whole box: account 3's
    # "server_side + engine" arm made the a. -> b. smoke run (17 Nov) move every message by the engine
    # and skip the DMS. The winner still names how Drive moves; mail stays an explicit choice.
    return "split"


def _export_identities_csv(account_id: int | None) -> tuple[str, int]:
    """This account's user mapping as the two-column file the DMS driver turns into Google's
    import map. Written from the account's own ledger, never the repo-root identities.csv the
    seeder leaves behind, which describes whichever tenants were seeded last."""
    import csv
    from config import Settings  # noqa: F811
    from db import MigrationDB
    db = MigrationDB(Settings(account_id=account_id).db_path)
    rows = [(r["source_email"], r["target_email"]) for r in db.all_identities() if r["entity_type"] == "user"]
    d = os.path.join(HERE, "logs", "dms", "_none" if account_id is None else str(account_id))
    os.makedirs(d, exist_ok=True)
    import hashlib
    tag = hashlib.sha256("\n".join(",".join(r) for r in sorted(rows)).encode()).hexdigest()[:8]
    path = os.path.join(d, f"identities-{len(rows)}u-{tag}.csv")      # named by content: see dms_migrate
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(("source_email", "target_email"))
        w.writerows(rows)
    return path, len(rows)


def _dms_needs_fresh(account_id: int | None) -> bool:
    """True when the target was reset after the last DMS import began: the console still holds that import's user map, and
    the next start reads it as a stale map and stops (rc 3; P3.5, 19 Nov 2026). A DMS job that crashed (rc != 0) did not
    import anything; one still running, or one that finished cleanly, did."""
    import run_watch
    try:
        for r in run_watch.list_runs(account_id, limit=5000):     # newest first
            if r["jobName"] == "reset target" and r.get("finishedAt") and r.get("rc") == 0:
                return True
            if r["jobName"] == "dms" and (r.get("running") or r.get("rc") == 0):
                return False
    except Exception:      # noqa: BLE001 - unknown means the usual start
        log.warning("could not read the run history to decide on a fresh DMS import", exc_info=True)
    return False


def _start_dms(account_id: int | None, *, require_clean: bool, why: str, fresh: bool = False,
               check_only: bool = False, link_mail_later: bool = False,
               only_users: list | None = None) -> tuple[bool, str]:
    """Ask Google's Data Migration Service to move this account's mail.

    dms_migrate.py --apply drives the Admin console: it asks the SOURCE super admin to
    approve a connection, then waits (--watch) and finishes the setup once they do. Nothing
    is moved until a person on the source side approves, so starting it is a request, not a
    commitment. `require_clean` is for after a split run: the mail this tool was meant to
    move first (link mail, rewritten) must have moved, or the DMS would carry it across
    unrewritten and the engine would then adopt that copy -- so it does not start over a
    failed, running or blocked user, and says so where an operator looks (an incident).
    """
    from config import Settings  # noqa: F811
    import run_watch
    import webui

    def decline(reason: str) -> tuple[bool, str]:
        try:
            run_watch.open_incident(
                kind="dms_not_started", title="The DMS was not started",
                summary=f"Not started automatically for account {account_id}: {reason}. Start it from the "
                        "migration page once that is dealt with.", account_id=account_id, job_name="dms",
                fingerprint=f"dms_not_started:{account_id}", severity="warn")
        except Exception as exc:      # noqa: BLE001 - the refusal stands even if it cannot be recorded
            print(f"could not record why the DMS was not started: {exc}", flush=True)
        return False, reason

    st = Settings(account_id=account_id)
    if getattr(st, "source_auth", "key") == "user":      # said, never an incident: there is nothing it could bring
        return False, ("without an administrator of the old Workspace there is no import by Google: Bitport migrates "
                       "every email itself")
    if require_clean:
        # Per user, not all or nothing (operator, 13 Nov 2026): dms_pipeline holds back only a user whose
        # mail the DMS could carry unrewritten (unfinished, failed link mail, new mail with a Drive link)
        # and starts the rest -- one user no longer holds every mailbox. What stays here: nobody finished.
        p = _migration_progress(account_id)
        if not p["done"] and not p.get("awaitingDms", 0):
            return decline("no user finished")
    if not (st.source_domain and st.target_admin):
        return decline("the account has no source domain or target admin set")
    env = webui._dms_env(account_id)
    if not env.get("DWD_PASSWORD"):
        # It used to launch anyway: a sign-in browser on a headless box, 200s
        # waiting for a human who could not see it, then exit 1 (incident #6).
        # Say what is missing where an operator looks instead.
        return decline("it needs a human: there is no Admin console login for the target "
                       f"admin ({st.target_admin}). Put DWD_PASSWORD_TARGET (and DWD_EMAIL if "
                       f"it is not {st.target_admin}) in /etc/bitport/accounts/{account_id}.env (or {webui.DWD_ENV_FILE}), mode 600, then "
                       "start the DMS from the Services page -- or run the import by hand in "
                       "the target Admin console")
    csv_path, n = _export_identities_csv(account_id)
    if not n:
        return decline("there are no users to map")
    dms_args = ["--watch", "720", "--until-done", "4320", "--timeout", "200",
                "--source-domain", st.source_domain, "--target-admin", st.target_admin]
    if st.source_admin:
        dms_args += ["--source-admin", st.source_admin]
    if fresh or _dms_needs_fresh(account_id):
        dms_args.append("--fresh-import")
    then = None
    if account_id is None:
        argv = [PY, "dms_migrate.py", "--apply", "--identities", csv_path] + dms_args
    else:
        # The whole procedure (operator, 13 Nov 2026): hold/ready decision recorded first, the import for the
        # ready users, confirmed to have started, then deltas until zero failed -- and after it, a verify of
        # every item with repair (the verify-after-dms follow-on), as its own job so its progress shows.
        argv = [PY, "dms_pipeline.py", "--account-id", str(account_id), "--identities", csv_path] + dms_args
        if check_only:
            argv.append("--check-only")
        then = ["verify-after-dms"]
        if link_mail_later:
            # No full verify behind it: link mail is still unrewritten, and a verify of every item is an exclusive
            # job that would hold this account's Drive batches for hours. It runs after dms_link_rewrite.
            argv.append("--link-mail-later")
            then = None
        if only_users:
            argv += ["--only-users", ",".join(only_users)]
    action = cpdb.begin_action("auto", "system", "dms.start", why, st.target_domain, {"users": n}, None, account_id)
    ok, detail = _run_admitted(argv, account_id, "dms", env=env, **({"then": then} if then else {}))
    cpdb.finish_action(action, "OK" if ok else "FAILED", detail)
    return ok, detail


def _start_discovery(account_id: int | None, source_domain: str, target_domain: str) -> tuple[bool, str]:
    """Index the source tenant (`main.py discover --include-mail`: files, folders, bytes, mail, and the
    ETA baseline) as soon as a pair is ready -- but only once this account's ledger maps THIS pair's
    users. A ledger outlives the pair it was built for, so a scan run over whatever is mapped could
    read the previous pair's tenant; that is refused, and says so, rather than scanning the wrong one."""
    path = _ledger_path(account_id)
    rows = []
    if os.path.isfile(path):
        with cpdb.ro(path) as conn:
            rows = conn.execute("SELECT source_email, target_email FROM identity_map "
                                "WHERE entity_type='user'").fetchall()
    if not rows:
        return False, "no users are mapped for this pair yet; it starts once they are"

    def dom(email: str) -> str:
        return email.rsplit("@", 1)[-1].strip().lower()
    src, tgt = source_domain.strip().lower(), target_domain.strip().lower()
    stale = {dom(r["source_email"]) for r in rows} - {src}
    stale |= {dom(r["target_email"]) for r in rows if r["target_email"]} - {tgt}
    if stale:
        # The warning mark is what makes the link dialog stay open and show this (see LinkDomainsDialog).
        return False, (f"\u26a0 the ledger still maps another pair's users ({', '.join(sorted(stale))}); "
                       "rebuild the identity map for this pair, then run Discover")
    return _run_admitted([PY, "main.py"] + _account_argv(account_id) + ["discover", "--include-mail"],
                         account_id, "discover")


_COUNT_NEXT: set = set()      # accounts whose next count waits for the one that runs


def _discover_when_mapped(proc, account_id: int | None) -> None:
    """After a detached identity-map build ends cleanly, index the source it just mapped. While an earlier count of this
    account runs, once after it: who signed in meanwhile was never counted (lesson 234)."""
    from config import Settings  # noqa: F811
    if proc.wait() != 0 or account_id in _COUNT_NEXT:
        return
    st = Settings(account_id=account_id)
    _COUNT_NEXT.add(account_id)
    try:
        while True:
            ok, detail = _start_discovery(account_id, st.source_domain or "", st.target_domain or "")
            if ok or "discover is already running" not in detail:
                break
            time.sleep(15)
    finally:
        _COUNT_NEXT.discard(account_id)
    log.info("discovery after the identity map (account %s): %s %s", account_id, "started" if ok else "not started", detail)


# The repair each account last started, so a follow-on that must see its result
# (the tally) can wait for it rather than count a target repair is still fixing.
_REPAIR_THREADS: dict = {}
# Each running repair's current step (repair.REPAIR_STEPS), for the Jobs page.
_REPAIR_PROGRESS: dict = {}


# The engine service that fills a tally service's gap.
TALLY_FIXES_WITH = {"drive_files": "drive", "drive_folders": "drive", "mail": "gmail",
                    "calendar": "calendar", "contacts": "contacts", "tasks": "tasks"}
AUTOFIX_EVERY_HOURS = 6


def _tally_follow(kind: str, users: list[str] | None) -> str:
    """A follow-on kind that carries its users: "tally@a,b" -- one string, so it
    travels in `then` and through the job queue unchanged."""
    return f"{kind}@{','.join(users)}" if users else kind


def _fix_after_tally(account_id: int | None, users: list[str] | None = None) -> tuple[bool, str]:
    """A tally that is not an exact copy sets its fix going, without anyone asking:
    SHORT -- the short services reopened for those users and migrated again (only
    what is missing is copied; everything mapped is skipped); DIFFERS -- repair
    (failed items, Drive stragglers, modified times, owed shares). OWED_TO_DMS waits
    on Google; more on the target is reported, never deleted. At most once per user
    per AUTOFIX_EVERY_HOURS, so a gap a fix cannot close is not retried in a loop."""
    from db import MigrationDB
    if users == []:
        return False, "no selected users to fix"
    view = _tally_view(account_id)
    wanted = {u.lower() for u in users} if users else None
    path = _ledger_path(account_id)
    if not os.path.isfile(path):
        return False, "no ledger"
    db = MigrationDB(path)
    short: dict[str, set] = {}
    differs: list[str] = []
    absent: list[str] = []
    try:
        for u in view.get("users") or []:
            who = u["user"]
            if wanted is not None and who.lower() not in wanted:
                continue
            # No target account at all is not a gap a fix closes. Live: a Run tally over
            # 300 users after target2's accounts were wiped read 295 SHORT, and this
            # migrated every one -- 294 accounts created, four hours, then OOM-killed.
            # Migrating a user who is not on the target is the operator's decision.
            if any(isinstance(v, dict) and v.get("usersAbsent")
                   for v in (u.get("services") or {}).values()):
                absent.append(who)
                continue
            if u["verdict"] not in ("SHORT", "DIFFERS") or db.autofixed_since(who, AUTOFIX_EVERY_HOURS):
                continue
            if u["verdict"] == "SHORT":
                # Mail is never re-moved here: a tally counts mail owed to the DMS as missing, and an
                # engine re-run of it is the mode the operator chose against (10 Nov 2026: environment@
                # was re-migrated by the engine automatically). Mail gaps are reported, not auto-fixed.
                gaps = {TALLY_FIXES_WITH[s] for s, v in (u.get("services") or {}).items()
                        if s in TALLY_FIXES_WITH and s != "mail" and isinstance(v, dict)
                        and v.get("expected") is not None and v.get("target") is not None
                        and v["target"] < v["expected"]}
                if gaps:
                    db.set_services_done(who, db.services_done(who) - gaps)
                    short[who] = gaps
                    db.note_autofix(who, "SHORT", "migrate " + ",".join(sorted(gaps)))
                    continue
            differs.append(who)
            db.note_autofix(who, u["verdict"], "repair")
    finally:
        db.close()
    did = []
    # An operator's pause of automatic repairs holds for every automatic follow-on, not only the
    # backlog dispatcher (10 Nov 2026: a tally's follow-on started a repair with repairs paused).
    repairs_on = _repair_policy(account_id)
    if short:
        services = sorted(set().union(*short.values()))
        svc, env, ordered = _mail_plan(services, "engine")
        argv = [PY, "main.py"] + _account_argv(account_id) + ["migrate", "--services", ",".join(svc)]
        if ordered:
            argv.append("--ordered")
        for who in sorted(short):
            argv += ["--user", who]
        ok, detail = _run_admitted(argv, account_id, "migrate", **({"env": env} if env else {}),
                                   then=_tally_follow("tally", sorted(short)))
        did.append(f"{len(short)} short user(s) migrated again for {', '.join(services)}: {detail}")
    if differs and repairs_on:
        _start_repair(account_id, why=f"started automatically: the tally found {len(differs)} "
                                      "user(s) whose items differ from the source")
        _start_tally_after_repair(account_id, differs)
        did.append(f"repair for {len(differs)} user(s) whose items differ")
    if absent:
        did.append(f"{len(absent)} user(s) left alone: no account on the target, so not "
                   "migrated -- start their migration if they should be")
    msg = "; ".join(did) or "nothing to fix: every tallied user is an exact copy, owed, or fixed within the window"
    log.info("tally fix for account %s: %s", account_id, msg)
    return True, msg


def _start_tally_after_repair(account_id: int | None, users: list[str] | None = None, check: bool = False) -> tuple[bool, str]:
    """Count the requested users once the run and any preceding repair are over.

    A selected-user follow-on counts only. Tally autofix can launch an account-wide
    repair, so only the full-account follow-on can invoke it. `check`: then the full check of them and its verdict --
    without an administrator no import by Google ends with one (lesson 275).
    """
    if users == []:
        return False, "no selected users to tally"

    def _go() -> None:
        prior = _REPAIR_THREADS.get(account_id)
        if prior is not None:
            prior.join()
        argv = [PY, "tally.py"] + _account_argv(account_id)
        for u in users or []:
            argv += ["--user", u]
        then = "tally_fix" if users is None else None
        if check:
            then = [*([then] if then else []), _tally_follow("verify-after-dms", users)]
        ok, detail = _run_admitted(argv, account_id, "user-tally", then=then)
        log.info("tally after the run for account %s: %s (%s)", account_id, ok, detail)

    threading.Thread(target=_go, name=f"tally-after-{account_id}", daemon=True).start()
    return True, "tally will run once repair finishes"


def _close_orphaned_repairs() -> int:
    """Mark every repair run a previous process left unfinished as interrupted."""
    import sqlite3 as _sq
    closed = 0
    for acct in accounts_auth.list_accounts():
        aid = acct.get("id") if isinstance(acct, dict) else acct
        path = _account_db_path(aid)
        if not path or not os.path.isfile(path):
            continue
        try:
            with _sq.connect(path, timeout=30) as conn:
                closed += conn.execute(
                    "UPDATE repair_runs SET finished_at=strftime('%Y-%m-%dT%H:%M:%SZ','now'), "
                    "error='interrupted: the API restarted while it ran' WHERE finished_at IS NULL").rowcount
                try:
                    import run_phases
                    run_phases.close_orphaned_repair(conn)
                except _sq.OperationalError:      # a ledger from before run_phases
                    pass
        except _sq.Error as exc:
            log.warning("could not close orphaned repairs for account %s: %s", aid, exc)
    if closed:
        log.info("closed %d repair run(s) a restart had cut off", closed)
    return closed


def _start_repair(account_id: int | None, why: str, *,
                  actor: str = "auto", role: str = "system",
                  verification_report: dict | None = None) -> tuple[bool, str]:
    """Fix what can be fixed without guessing -- the same work /api/v2/repair/{id} does
    by hand (repair.run_all), backgrounded because the ACL reconcile takes minutes. The
    two share this one implementation so they cannot drift (see _repair_payload's own
    comment on exactly that, above).

    Called with no guard of its own: the only caller is _follow_on, which only reaches
    here the instant after a job_admission slot this account held has been released, so
    there is nothing left running to collide with. The manual endpoint keeps its own
    check (a migration in progress) because a person can press it at any time.
    """
    from config import Settings  # noqa: F811
    from auth import AuthManager
    from db import MigrationDB
    import repair

    finished = job_admission.finished(account_id)
    if finished:
        return False, "Not started: " + finished

    def _go() -> None:
        try:
            st = Settings(account_id=account_id)
            d = MigrationDB(st.db_path)
            run_id = d.repair_started()
            _note_phase(account_id, "repair", "RUNNING")
            try:
                _REPAIR_PROGRESS[account_id] = {"startedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "index": 0,
                                                 "total": len(repair.REPAIR_STEPS), "step": "starting"}
                out = repair.run_all(d, AuthManager(st), st, apply=True,
                                     progress=lambda i, n, name: _REPAIR_PROGRESS.get(account_id, {}).update(
                                         index=i, total=n, step=name))
                if verification_report is not None:
                    out["verified_gmail_labels"] = repair.repair_verified_gmail_labels(
                        AuthManager(st), d, st, verification_report, apply=True)
                for e in out.get("errors") or []:
                    log.warning("repair account %s: %s", account_id, e)
                d.repair_finished(run_id, repair.summarise(out))
                _note_phase(account_id, "repair", "DONE")
            except Exception as exc:      # noqa: BLE001
                d.repair_finished(run_id, "", str(exc)[:500])
                _note_phase(account_id, "repair", "FAILED", str(exc)[:300])
                raise
            finally:
                _REPAIR_PROGRESS.pop(account_id, None)
                _DETAIL_CACHE.invalidate(("migration_detail", account_id))
                d.close()
        except Exception as exc:      # noqa: BLE001
            log.warning("repair failed for account %s: %s", account_id, exc)

    action = cpdb.begin_action(actor, role, "repair.start", why, str(account_id), {}, None, account_id)
    t = threading.Thread(target=_go, name=f"repair-{account_id}", daemon=True)
    _REPAIR_THREADS[account_id] = t
    t.start()
    cpdb.finish_action(action, "OK", "repair started")
    _DETAIL_CACHE.invalidate(("migration_detail", account_id))
    return True, "repair started; it checks each grant against the target and takes a few minutes"


def _not_waiting_on_the_import(conn, path: str, users: list[str]) -> list[str]:
    """Lesson 15: the backlog verify started on users whose mail a split run left to Google's import before that
    import had run, and held the client's import out for 4 hours. A user with mail deferred to the import and no
    mailbox count yet (the count check runs when the import finishes) waits; their findings keep."""
    from config import DEFERRED_TO_DMS
    import run_watch
    counted = run_watch._latest_mail_verdicts(path)
    out = []
    for user in users:
        owed = conn.execute("SELECT 1 FROM audit_log WHERE source_user=? AND status=? AND item_type='message' LIMIT 1",
                            (user, DEFERRED_TO_DMS)).fetchone()
        if owed and user.lower() not in counted:
            continue
        out.append(user)
    return out


def _dispatch_verification_repairs():
    from db import MigrationDB
    import verification_repairs
    if job_queue.waiting():
        return  # operator requests take priority over historical backfill
    if verification_repairs.deploy_pending():
        return  # a deploy is waiting for an idle box: start nothing that would hold it for hours
    try:
        with cpdb.ro() as conn:
            approved = {r[0] for r in conn.execute(
                "SELECT account_id FROM migration_lifecycle WHERE approved_at IS NOT NULL")}
    except sqlite3.Error as exc:      # no control-plane tables to read: nothing reads as approved, as before
        log.warning("repair dispatcher: approvals not read (%s); treating none as approved", exc)
        approved = set()
    for acct in accounts_auth.list_accounts():
        aid = acct.get("id") if isinstance(acct, dict) else acct
        if aid in approved:
            continue    # approved: finished, so no repair starts on it (lesson 130)
        path = _account_db_path(aid)
        t = _REPAIR_THREADS.get(aid)
        if not path or not os.path.isfile(path) or (t is not None and t.is_alive()):
            continue
        if _ab_running_for(aid):
            continue
        d = MigrationDB(path)
        try:
            try:
                # Rows the ledger alone can close (mapped since, owed to the DMS): no Google read, every pass.
                closed = verification_repairs.reconcile_ledger(d)
                if closed:
                    log.info("verification queue account %s: %d row(s) closed on ledger evidence", aid, closed)
            except Exception as exc:      # noqa: BLE001 - housekeeping; never stops the dispatcher
                log.warning("verification queue reconcile failed for account %s: %s", aid, exc)
            if not verification_repairs.enabled(d):
                with cpdb.ro() as conn:
                    globally_idle = conn.execute("SELECT 1 FROM active_jobs LIMIT 1").fetchone() is None
                if globally_idle:
                    verification_repairs.reconcile_stopped_verification(d)
            # More users than workers (VERIFY_MAX_WORKERS): each worker takes the next user the moment it
            # frees up, so one big mailbox no longer holds three finished slots idle for hours (info@'s
            # 40,000 messages kept the batch open 90 minutes after the other three users were done).
            users = [u for u in _not_waiting_on_the_import(d.conn, path, verification_repairs.due_users(d))
                     if not verification_repairs.only_accepted(d.conn, u)][:BACKLOG_USERS]
        finally:
            d.close()
        if not users:
            continue
        admitted, _ = job_admission.try_admit(aid, "verify")
        if not admitted:
            continue
        # Only the services with something open: a backlog repair of Drive findings never re-reads the mailbox.
        argv = [PY, "verify_sample.py"] + _account_argv(aid) + ["--repair-after-user", "--scope-to-findings"]
        for user in users:
            argv += ["--user", user]
        try:
            ok, detail = _start_admitted(argv, aid, "verify",
                                         dict(os.environ, VERIFY_WORKERS="auto", VERIFY_YIELD_TO_DEPLOY="1"))
            if not ok:
                job_admission.release(aid, "verify")
            log.info("verification repair backlog account %s: %s", aid, detail)
        except Exception:
            job_admission.release(aid, "verify")
            raise


def _ab_running_for(account_id, progress_path: str | None = None) -> bool:
    """Is a same-user A/B (ab_transfer.py) alive for this account? It is not an admitted job, so
    between its own steps the account looks idle and the backlog verifier slipped in: it repaired
    (copied mail into) the user under test and overwrote its verification rows mid-comparison.
    A progress file with no account (written before it carried one) holds every account back."""
    try:
        with open(progress_path or os.path.join(HERE, "logs", "ab_progress.json")) as fh:
            p = json.load(fh)
        if not p.get("running") or not p.get("pid"):
            return False
        os.kill(int(p["pid"]), 0)
    except (OSError, ValueError):
        return False
    return p.get("accountId") in (None, account_id)


async def _verification_repair_loop():
    while True:
        try:
            await _off_loop(_dispatch_verification_repairs)
        except Exception:
            log.exception("verification repair backlog dispatcher failed")
        await asyncio.sleep(60)


def _follow_users(kind: str) -> list[str] | None:
    return [u for u in kind.split("@", 1)[1].split(",") if u] if "@" in kind else None


# Every service the parity gate requires (parity_gate.SERVICES), Chat out of scope by default. Without "directory" the
# gate read every user NOT_VERIFIED after an automatic check, so no migration could reach PARITY on its own
# (infinexcreation.com, 26 Dec 2026, lesson 118). The verifier drops it again for a migration without admin rights.
VERIFY_AFTER_DMS_SERVICES = "drive,gmail,calendar,contacts,tasks,directory"


def _paused_by_a_person(account_id: int | None) -> bool:
    """A person switched this migration's automatic repairs off and nobody has switched them on since: they stay off until
    somebody does. Every other pause is Bitport's own (a run or a check was stopped), and the next full check ends it."""
    with cpdb.ro() as c:
        last = c.execute("SELECT action FROM operator_actions_log WHERE target=? AND outcome='OK' AND action IN "
                         "('repair-policy.pause', 'repair-policy.resume') ORDER BY id DESC LIMIT 1",
                         (f"account {account_id}",)).fetchone()
    return bool(last) and last[0] == "repair-policy.pause"


def _start_verify_after_dms(account_id: int | None, users: list[str] | None = None) -> tuple[bool, str]:
    """After the DMS reports zero failed emails: a verify of every item of every user, each user repaired
    as it is checked (operator, 13 Nov 2026: report AND repair, with its progress shown). Its own admitted
    job, named verify, so the Jobs page shows it and its [n/total] progress; repairs are switched on for
    the account first, by the operator's standing choice -- unless a person paused them (lesson 288).
    Without an administrator nothing is imported: it follows the run itself, for the run's `users` when it had some."""
    from db import MigrationDB
    import verification_repairs
    if users == []:
        return False, "no selected users to check"
    prior = _REPAIR_THREADS.get(account_id)
    if prior is not None and prior.is_alive():
        # Not beside it. Owed by the repair from here on, so an API that stops meanwhile still starts it.
        kind = _tally_follow("verify-after-dms", users)
        owed = _owe(account_id, "repair", [kind])
        threading.Thread(target=lambda: (prior.join(), _run_follow_ons(account_id, "repair", [kind], owed)),
                         name=f"check-after-{account_id}", daemon=True).start()
        return True, "starts once the repair that is running has finished"
    d = MigrationDB(_account_db_path(account_id))
    try:
        # Not while link mail is still owed its delivery or rewrite: on 7 Dec 2026 (a. -> b.) this verify started over
        # 9,234 refused link emails, read stale differences for every held user, and was stopped by hand. The next DMS
        # to finish (after the rerun clears them) starts it.
        # Holds the ledger itself proves are done (mapped, receipt VERIFIED, links rewritten) are history, not a
        # debt: cleared first, so they cannot hold this verify (lesson 9: p197's were cleared by hand).
        import repair
        repair.clear_proven_split_holds(d, apply=True)
        owed = d.conn.execute("SELECT COUNT(*) FROM audit_log WHERE item_type='message' AND status='FAILED_SPLIT'").fetchone()[0]
        if owed:
            log.info("verify after the DMS (account %s) waits: %d link email(s) still to be delivered or rewritten",
                     account_id, owed)
            return False, f"waits: {owed} link email(s) still to be delivered or rewritten; a rerun of mail clears them"
        if not _paused_by_a_person(account_id):
            verification_repairs.enable(d, operator=True)
    finally:
        d.close()
    argv = [PY, "verify_sample.py"] + _account_argv(account_id) + [
        "--services", VERIFY_AFTER_DMS_SERVICES, "--limit", "0", "--repair-after-user"]
    for u in users or []:
        argv += ["--user", u]
    # Then the parity gate (the 10/10 plan): its verdict lands in the reports and, unless PARITY, an incident.
    ok, detail = _run_admitted(argv, account_id, "verify", then=["parity-gate"])
    log.info("verify after the DMS (account %s): %s %s", account_id, "started" if ok else "not started", detail)
    return ok, detail


def _follow_on(kind: str, account_id: int | None) -> None:
    """What a job that just exited cleanly asked to have done next."""
    if kind in ("repair", "dms"):
        import failpoints
        try:
            import accounts_auth
            dom = (accounts_auth.get_tenant_config(account_id, "target") or {}).get("domain", "")
        except Exception:      # noqa: BLE001 - no domain, no failpoint
            dom = ""
        failpoints.hit(f"followon.{kind}.start", domain=dom)
    if kind.startswith("verify-repair:"):
        # Compatibility with already queued launches: the durable scanner will
        # freshly verify each unresolved user and use only scoped repair paths.
        from db import MigrationDB
        import verification_repairs
        d = MigrationDB(_account_db_path(account_id))
        try:
            verification_repairs.enable(d)
        finally:
            d.close()
    elif kind == "repair":
        if _paused_by_a_person(account_id):
            _note_phase(account_id, "repair", "DONE", "not run: automatic repairs are paused")
            return
        _start_repair(account_id, why="started automatically: the migration finished cleanly, so any "
                                      "failures it left (a rate-limit burst, a grantee not yet on Google "
                                      "when it was tried, ...) are checked against the target and fixed now, "
                                      "without waiting for anyone to press Repair")
    elif kind == "dms":
        if account_id in _EARLY_DMS:
            _EARLY_DMS.discard(account_id)      # already started when the mail pass ended
            log.info("DMS for account %s already started at the end of the mail pass", account_id)
            return
        _start_dms(account_id, require_clean=True, why="started automatically: the split migration finished cleanly, "
                                                       "so the mail it left for the DMS is now owed")
    elif kind.split("@")[0] == "verify-after-dms":
        _start_verify_after_dms(account_id, _follow_users(kind))
    elif kind == "parity-gate":
        import parity_gate
        verdict = parity_gate.record(account_id, _account_db_path(account_id))["verdict"]
        log.info("parity gate for account %s: %s", account_id, verdict)
        # A catch-up's report is built before its check and this gate: built again, graded by the gate (lesson 141).
        import run_watch
        run_watch.regrade_last_migration(account_id, _watch_make_report, only_unverified=True)
    elif kind.split("@")[0] == "tally":
        _start_tally_after_repair(account_id, _follow_users(kind))
    elif kind.split("@")[0] == "tally-check":
        _start_tally_after_repair(account_id, _follow_users(kind), check=True)
    elif kind.split("@")[0] == "tally_fix":
        _fix_after_tally(account_id, _follow_users(kind))


def _ledger_path(account_id: int | None) -> str:
    from config import Settings  # noqa: F811
    return Settings(account_id=account_id).db_path


def _open_accounts(op) -> list[dict]:
    """Every account this login may open: its own and the migrations it owns; a superadmin, all of them."""
    if op.is_superadmin:
        return accounts_auth.list_accounts()
    return [dict(a) for a in map(accounts_auth.get_account, [op.login_id, *accounts_auth.owned_migrations(op.login_id)]) if a]


# Runs that only look at what is there. Account 5 has two of them for each run that did something: the History page
# leaves them out until asked, and before the limit, or the latest 200 would hold no migration at all.
CHECK_RUNS = ("verify", "verify-tenant", "user-tally", "tally", "repair", "discover")


def _history_of_everyone(op, limit: int = 200, skip: tuple = (), fold: bool = False) -> dict:
    """The runs of every migration this login may open, newest first, each naming its account; `clients` names those."""
    runs, clients = [], {}
    for a in _open_accounts(op):
        aid = a["id"]
        got = _history_view(aid, limit + 1, skip, fold)["runs"]
        if got:
            runs += [{**r, "accountId": aid} for r in got]
            clients[aid] = {"name": accounts_auth.client_name(a), **{
                side: (accounts_auth.get_tenant_config(aid, side) or {}).get("domain") or "" for side in ("source", "target")}}
    runs.sort(key=lambda r: r["startedAt"] or "", reverse=True)
    return {"accountId": None, "runs": runs[:limit], "more": len(runs) > limit, "clients": clients}


def _history_view(account_id: int | None, limit: int = 200, skip: tuple = (), fold: bool = False) -> dict:
    """Every run this account has ever had -- migrate, delta, seed, reset, wipe,
    full-setup, verify, tally, dms, trim-filler, repair -- newest first, `skip`ped
    kinds aside, `limit` at a time; `more` says older ones exist. `fold`: catch-ups that
    ended clean one after another are one row (run_watch.fold_repeats), before the limit.

    Almost all of it comes from run_watch.list_runs: every job that has ever passed
    through job admission registers in run_events regardless of which process
    launched it (see CLAUDE.md), so nothing here had to change for webui.py's own
    jobs to show up. repair is the one exception -- _start_repair runs as a plain
    background thread rather than an admitted subprocess, so it keeps its own small
    table (repair_runs, in the account's own ledger) instead; merged in here rather
    than changing how repair is launched.
    """
    import run_watch
    runs = run_watch.list_runs(account_id, limit=None if fold else limit + 1, skip=skip)
    path = _ledger_path(account_id)
    if os.path.isfile(path) and "repair" not in skip:
        try:
            with cpdb.ro(path) as conn:
                for r in conn.execute(
                        "SELECT started_at, finished_at, summary, error FROM repair_runs "
                        "ORDER BY id DESC LIMIT ?", (-1 if fold else limit + 1,)).fetchall():
                    runs.append({
                        "jobName": "repair", "pid": None,
                        "startedAt": r["started_at"], "finishedAt": r["finished_at"],
                        "rc": None if r["finished_at"] is None else (1 if r["error"] else 0),
                        "detail": r["error"] or r["summary"] or "",
                        "running": r["finished_at"] is None,
                    })
        except Exception:      # noqa: BLE001 - a ledger from before repair_runs existed
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
    runs.sort(key=lambda r: r["startedAt"] or "", reverse=True)
    if fold:
        runs = run_watch.fold_repeats(runs)
    return {"accountId": account_id, "runs": runs[:limit], "more": len(runs) > limit}


def _verification_view(account_id: int | None) -> dict:
    """Every user's last one-to-one verification, from that account's own ledger, through a
    true read-only connection so polling this never contends with a running migration for
    the ledger's write lock. The rollup itself is db.verification_rollup -- shared with
    MigrationDB.one_to_one_summary (the run report's own source) so the two can never
    disagree about the same ledger.

    A user the checker has never looked at is NOT_VERIFIED -- not "fine": a page that
    showed nothing for them would read as a pass."""
    from config import Settings  # noqa: F811
    import db as db_module
    st = Settings(account_id=account_id)
    out: dict = {"accountId": account_id, "onComplete": st.verify_on_complete,
                 "perService": st.verify_sample_per_service, "users": [],
                 "totals": {"IDENTICAL": 0, "DIFFERENCES": 0, "INCOMPLETE": 0, "NOT_VERIFIED": 0}}
    path = _ledger_path(account_id)
    if not os.path.isfile(path):
        return out
    with cpdb.ro(path) as conn:
        users = conn.execute("SELECT source_email, target_email, status, services_done FROM identity_map "
                             "WHERE entity_type='user' ORDER BY source_email").fetchall()
        try:
            rows = conn.execute("SELECT * FROM user_verification ORDER BY service").fetchall()
        except sqlite3.OperationalError:          # a ledger from before this table existed
            rows = []
        try:
            repairs = conn.execute("SELECT source_user,state,started_at,finished_at,summary "
                                   "FROM verification_repairs ORDER BY started_at DESC").fetchall()
        except sqlite3.OperationalError:
            repairs = []
    verifications = db_module.parse_user_verification_rows(rows)
    with cpdb.ro(path) as receipt_conn:
        pending = db_module.pending_mail_checks(receipt_conn)
        expected_services = db_module.expected_verification_services(receipt_conn)
        pending_diagnostics = db_module.pending_mail_diagnostics(receipt_conn)
    rollup = db_module.verification_rollup(users, verifications, pending_items=pending, expected_services=expected_services, pending_diagnostics=pending_diagnostics)
    latest_repairs = {}
    for r in repairs:
        latest_repairs.setdefault(r["source_user"], dict(r))
    for user in rollup["users"]:
        user["automaticRepair"] = latest_repairs.get(user["user"])
    return {**out, **rollup}


def _repair_policy(aid: int, enabled: bool | None = None) -> bool:
    from db import MigrationDB
    import verification_repairs
    path = _account_db_path(aid)
    if not path or not os.path.isfile(path):
        return False
    d = MigrationDB(path)
    try:
        if enabled is True:
            verification_repairs.enable(d, operator=True)      # the operator's switch: overrides a pause
        elif enabled is False:
            verification_repairs.pause(d)
        return verification_repairs.enabled(d)
    finally:
        d.close()


def _migration_checks_view(account_id, offset=0):
    out = {"accountId": account_id, "storage": [], "repairQueue": [], "queueTotals": [], "repairActions": [], "actionTotals": [], "mailRecovery": [], "offset": offset,"acceptanceRuns":[],"manifestTotals":[],"receiptTotals":[],"transferRoutes":[]}
    path = _ledger_path(account_id)
    if not os.path.isfile(path):
        return out
    with cpdb.ro(path) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "migration_acceptance_runs" in tables:
            out["acceptanceRuns"]=[{**dict(row),"services":json.loads(row["services"]),"report":json.loads(row["report"] or "{}")} for row in conn.execute("SELECT * FROM migration_acceptance_runs ORDER BY started_at DESC LIMIT 50")]
        if "migration_source_manifest" in tables:
            out["manifestTotals"]=[dict(row) for row in conn.execute("SELECT service,state,COUNT(*) AS count FROM migration_source_manifest WHERE run_id IN (SELECT run_id FROM migration_acceptance_runs r WHERE r.rowid=(SELECT x.rowid FROM migration_acceptance_runs x WHERE x.source_user=r.source_user ORDER BY x.started_at DESC,x.rowid DESC LIMIT 1)) GROUP BY service,state")]
        if "migration_item_receipts" in tables:
            out["receiptTotals"]=[dict(row) for row in conn.execute("SELECT service,status AS state,COUNT(*) AS count FROM migration_item_receipts GROUP BY service,status")]
        out["transferRoutes"]=[{**dict(row),"decision":json.loads(row["error_message"] or "{}")} for row in conn.execute("SELECT source_user,item_id,status,error_message FROM audit_log WHERE item_type='transfer_route' ORDER BY timestamp DESC LIMIT 200 OFFSET ?",(offset,))]
        if "migration_storage_snapshots" in tables:
            rows = conn.execute("SELECT s.* FROM migration_storage_snapshots s WHERE id=(SELECT MAX(id) "
                                "FROM migration_storage_snapshots WHERE source_user=s.source_user AND phase=s.phase) "
                                "ORDER BY observed_at DESC LIMIT 200").fetchall()
            out["storage"] = [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]
        if "finding_repair_actions" in tables:
            out["actionTotals"] = [dict(r) for r in conn.execute(
                "SELECT state,COUNT(*) AS count FROM finding_repair_actions GROUP BY state")]
            out["repairActions"] = [{**dict(r), "detail": json.loads(r["detail"])} for r in conn.execute(
                "SELECT * FROM finding_repair_actions ORDER BY checked_at DESC,source_user,service,item_id LIMIT 200 OFFSET ?", (offset,))]
        if "mail_recovery_attempts" in tables:
            out["mailRecovery"] = [dict(r) for r in conn.execute(
                "SELECT source_user,source_id,target_user,state,target_id,updated_at FROM mail_recovery_attempts "
                "ORDER BY updated_at DESC LIMIT 200 OFFSET ?", (offset,))]
        if "verification_repair_queue" in tables:
            out["queueTotals"] = [dict(r) for r in conn.execute(
                "SELECT state,COUNT(*) AS count FROM verification_repair_queue GROUP BY state")]
            out["repairQueue"] = [{**dict(r), "detail": json.loads(r["detail"])} for r in conn.execute(
                "SELECT * FROM verification_repair_queue ORDER BY CASE WHEN state IN ('RESOLVED','OUT_OF_SCOPE') THEN 1 ELSE 0 END,"
                "last_seen DESC,source_user,service,finding_key LIMIT 200 OFFSET ?", (offset,))]
    return out


def _dms_importing(account_id: int | None) -> bool:
    return any(j.get("job_name") == "dms" and j.get("account_id") == account_id and job_admission.is_live(j)
               for j in job_admission.list_active())


class RunTenantVerification(WriteAction):
    account_id: int | None = None


def _tally_view(account_id: int | None) -> dict:
    """Every user's last per-user tally, from that account's own ledger, through a true
    read-only connection -- same shape and same reasoning as _verification_view just
    above, for tally.tally_user_and_save/db.user_tally instead of verify_sample's
    user_verification. NOT the whole-tenant fidelity number ("Run tally" on the reports
    panel); this is per user, and a user nobody has tallied yet is NOT_TALLIED, never a
    blank."""
    from config import Settings  # noqa: F811
    import db as db_module
    st = Settings(account_id=account_id)
    out: dict = {"accountId": account_id, "onComplete": st.tally_on_complete, "users": [],
                 "totals": {"COMPLETE": 0, "SHORT": 0, "OWED_TO_DMS": 0, "UNKNOWN": 0, "NOT_TALLIED": 0}}
    path = _ledger_path(account_id)
    if not os.path.isfile(path):
        return out
    with cpdb.ro(path) as conn:
        users = conn.execute("SELECT source_email, target_email, status, services_done FROM identity_map "
                             "WHERE entity_type='user' ORDER BY source_email").fetchall()
        try:
            rows = conn.execute("SELECT * FROM user_tally ORDER BY source_user").fetchall()
        except sqlite3.OperationalError:          # a ledger from before this table existed
            rows = []
        deferred = db_module.deferred_mail_by_user(conn)
    tallies = db_module.parse_user_tally_rows(rows)
    rollup = db_module.tally_rollup(users, tallies, deferred)
    return {**out, **rollup}


class DmsStart(WriteAction):
    account_id: int | None = None
    # A new import with these users, replacing the console's map. Needed when the users changed: a delta on
    # another run's map re-runs THAT run's users (a. -> b., 18 Nov 2026: the 11-user pilot map, 0 imported).
    fresh_import: bool = False
    # No import: only the check of what the last one delivered, labels, the verify and the gate -- for a restart
    # after a fix to the check itself, where re-importing every email costs about 1h40m (a. -> b., 20 Nov 2026).
    check_only: bool = False
    # The DMS carries every message now, link mail unrewritten; dms_link_rewrite.py repairs it after Drive (2 Dec 2026).
    link_mail_later: bool = False
    # Only these source users (a pilot); empty = everyone the handoff lets through.
    only_users: list[str] = Field(default_factory=list)


# -- Server-side copy safety test (copy_safety.py) ---------------------------------
class CopySafetyStart(WriteAction):
    account_id: int | None = None
    user: str = Field(min_length=3)
    per_type: int = Field(default=2, ge=1, le=10)
    settle_min: float = Field(default=10, ge=0, le=120)


# -- Move route probe (move_probe.py) ---------------------------------------------------
class MoveProbeStart(WriteAction):
    account_id: int | None = None


# -- Mirror ---------------------------------------------------------------------------
# A target kept as a continuously updated copy of its source (mirror.py). Settings
# live in the control plane (mirror_scheduler.py); cycles, held deletions and
# conflicts in the account's own ledger. A cycle is always the job "mirror".
MIRROR_POLL_SEC = 60
LIFECYCLE_POLL_SEC = 3600       # lifecycle.sweep: approvals, teardowns, orphaned sign-ins


def _mirror_busy(account_id: int | None) -> bool:
    """A mirror job running or queued for this pair. The cycle refuses to overlap
    itself anyway; this is what stops asking for one that would only be refused."""
    try:
        import background_delta
        if background_delta.config(account_id).get("background"):
            why = background_delta.waiting_reason(account_id)
            if why:
                return True
        # A migration or delta of the same pair is writing to the same items: a cycle
        # waits for it rather than racing it.
        if any(r["account_id"] == account_id and r["job_name"] in ("mirror", "migrate", "delta")
               for r in job_admission.list_active()):
            return True
        return any(r["job_name"] == "mirror" for r in job_queue.waiting(account_id))
    except Exception:      # noqa: BLE001 - unknown is not busy; the cycle's own lock decides
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return False


def _start_mirror(account_id: int | None, decide: str | None = None) -> tuple[bool, str]:
    import background_delta
    if _adminless(account_id):
        from mirror_scheduler import NEEDS_ADMIN
        return False, NEEDS_ADMIN
    if background_delta.config(account_id).get("background") and not decide:
        why = background_delta.waiting_reason(account_id)
        if why:
            background_delta.state(account_id, "OFF" if "switched off" in why else "WAITING", why)
            return False, why
    if _mirror_busy(account_id):
        return False, ("a mirror cycle, a migration or a delta of this pair is already running "
                       "or queued -- a cycle waits for it rather than racing it")
    argv = [PY, "main.py"] + _account_argv(account_id) + ["mirror"]
    if decide:
        argv += ["--decide", decide]
    if background_delta.config(account_id).get("background") and not decide:
        why = background_delta.waiting_reason(account_id)
        if why:
            background_delta.state(account_id, "WAITING", why)
            return False, why
        admitted, detail = job_admission.try_admit(account_id, "mirror")
        if not admitted:
            return False, detail  # Background work never occupies a foreground queue place.
        try:
            return _start_admitted(argv, account_id, "mirror", dict(os.environ,
                USER_WORKERS="1", DRIVE_FILE_WORKERS="1", MIGRATE_PROCESSES="1"))
        except Exception:
            job_admission.release(account_id, "mirror")
            raise
    return _run_admitted(argv, account_id, "mirror")


def _mirror_last_cycles(account_id: int | None) -> dict:
    import mirror_scheduler as ms
    path = _ledger_path(account_id)
    return ms.last_cycles(path) if os.path.isfile(path) else {}


def _mirror_view(account_id: int) -> dict:
    """Everything the Mirror page shows for one pair. Counts, never a blended
    percentage; lag with no good cycle yet is None, which the page reads as Unknown."""
    import mirror
    import mirror_scheduler as ms
    from config import Settings  # noqa: F811
    st = Settings(account_id=account_id)
    cfg = ms.get_settings(account_id)
    import background_delta
    out: dict = {
        "accountId": account_id, "sourceDomain": st.source_domain, "targetDomain": st.target_domain,
        "settings": {"enabled": cfg["enabled"], "intervalMin": cfg["interval_min"],
                     "deletionMode": cfg["deletion_mode"], "capPct": cfg["cap_pct"],
                     "deletionsPaused": cfg["deletions_paused"], "enabledAt": cfg["enabled_at"],
                     "updatedBy": cfg["updated_by"], "updatedAt": cfg["updated_at"],
                     "users": cfg.get("users")},
        "minIntervalMin": ms.MIN_INTERVAL_MIN, "lagIntervals": ms.LAG_INTERVALS,
        "running": any(r['account_id'] == account_id and r['job_name'] == 'mirror'
                       for r in job_admission.list_active()), "cycles": [], "lastCycle": None,
        "lastGoodAt": None, "lagSeconds": None, "behind": None,
        "waiting": {"retry": 0, "held": 0}, "held": [], "conflicts": [], "conflictCount": 0,
        "cannotMirror": mirror.CANNOT_MIRROR,
        "backgroundFollowup": background_delta.config(account_id),
    }
    if cfg['enabled'] and out['backgroundFollowup'].get('background'):
        why = background_delta.waiting_reason(account_id)
        if why and not out['running']:
            out['backgroundFollowup'].update(state='WAITING', detail=why)
    path = _ledger_path(account_id)
    if not os.path.isfile(path):
        return out
    try:
        with cpdb.ro(path) as conn:
            cycles = [dict(r) for r in conn.execute(
                "SELECT * FROM mirror_cycles ORDER BY id DESC LIMIT 20").fetchall()]
            held = [dict(r) for r in conn.execute(
                "SELECT id, source_user, service, item_type, name, target_id, detail, created_at "
                "FROM mirror_deletions WHERE status='awaiting' ORDER BY id LIMIT 200").fetchall()]
            held_n = conn.execute("SELECT COUNT(*) FROM mirror_deletions WHERE status='awaiting'").fetchone()[0]
            conflicts = [dict(r) for r in conn.execute(
                "SELECT source_user, service, item_id, target_id, name, detail, at "
                "FROM mirror_conflicts ORDER BY id DESC LIMIT 50").fetchall()]
            conflict_n = conn.execute("SELECT COUNT(*) FROM mirror_conflicts").fetchone()[0]
            retry_n = conn.execute("SELECT COUNT(*) FROM mirror_retry").fetchone()[0]
    except sqlite3.OperationalError:      # a ledger from before the mirror
        return out

    def _parse(c: dict) -> dict:
        for k in ("counts", "by_service", "errors", "unknown", "users"):
            try:
                c[k] = json.loads(c[k]) if c.get(k) else ({} if k in ("counts", "by_service", "users") else [])
            except (TypeError, ValueError):
                c[k] = {} if k in ("counts", "by_service", "users") else []
        return {"id": c["id"], "startedAt": c["started_at"], "finishedAt": c["finished_at"],
                "status": c["status"], "calls": c["calls"], "counts": c["counts"],
                "byService": c["by_service"], "errors": c["errors"], "unknown": c["unknown"],
                "users": c["users"], "deletionsProposed": c["deletions_proposed"],
                "deletionsApplied": c["deletions_applied"], "deletionsHeld": c["deletions_held"],
                "conflicts": c["conflicts"]}

    out["cycles"] = [_parse(c) for c in cycles]
    out["lastCycle"] = out["cycles"][0] if out["cycles"] else None
    good = next((c for c in out["cycles"] if c["status"] in ("ok", "partial") and c["finishedAt"]), None)
    if good:
        out["lastGoodAt"] = good["finishedAt"]
        lag = time.time() - (ms.lag_since(cfg, {"good": ms._epoch(good["finishedAt"])}) or time.time())
        out["lagSeconds"] = max(0, int(lag))
        out["behind"] = bool(cfg["enabled"]) and lag > ms.LAG_INTERVALS * cfg["interval_min"] * 60
    out["waiting"] = {"retry": retry_n, "held": held_n}
    out["held"] = [{"id": h["id"], "sourceUser": h["source_user"], "service": h["service"],
                    "itemType": h["item_type"], "name": h["name"], "targetId": h["target_id"],
                    "detail": h["detail"], "createdAt": h["created_at"]} for h in held]
    out["conflicts"] = [{"sourceUser": c["source_user"], "service": c["service"],
                         "itemId": c["item_id"], "targetId": c["target_id"], "name": c["name"],
                         "detail": c["detail"], "at": c["at"]} for c in conflicts]
    out["conflictCount"] = conflict_n
    return out


class MirrorSettingsBody(WriteAction):
    account_id: int | None = None
    enabled: bool
    interval_min: int = Field(ge=5, le=1440)
    deletion_mode: Literal["mirror", "keep"]
    cap_pct: float = Field(gt=0, le=100)
    # One migration's users, or None for every user a migration finished.
    users: list[str] | None = None
    background: bool | None = None
    follow_domains: bool | None = None
    source_recovery_admins: list[str] | None = Field(default=None, max_length=3)
    target_recovery_admins: list[str] | None = Field(default=None, max_length=3)


class MirrorAccount(WriteAction):
    account_id: int | None = None


class MirrorDecision(WriteAction):
    account_id: int | None = None
    decision: Literal["apply", "keep"]


async def _mirror_loop() -> None:
    """Start due cycles, watch the lag, and tally each mirrored pair once a night."""
    import mirror_scheduler as ms
    import run_watch
    sched = ms.Scheduler(
        start_cycle=_start_mirror,
        start_tally=lambda aid: _run_admitted([PY, "tally.py"] + _account_argv(aid), aid, "user-tally"),
        is_busy=_mirror_busy, last_cycles=_mirror_last_cycles,
        open_incident=run_watch.open_incident)
    while True:
        try:
            await asyncio.sleep(MIRROR_POLL_SEC)
            await _off_loop(sched.tick)
        except asyncio.CancelledError:
            raise
        except Exception as exc:      # noqa: BLE001 - the loop must outlive a bad look
            log.warning("mirror scheduler pass failed: %r", exc)


def _note_phase(account_id: int | None, name: str, state: str, note: str = "") -> None:
    """A follow-on's state on the account's latest run record (run_phases.py). A report only:
    no ledger, no record or any error is skipped."""
    try:
        path = _account_db_path(account_id)
        if not path or not os.path.isfile(path):
            return
        from db import MigrationDB
        import run_phases
        d = MigrationDB(path)
        try:
            run_phases.set_state(d, None, name, state, note)
        finally:
            d.close()
    except Exception as exc:      # noqa: BLE001
        log.debug("could not note phase %s=%s for account %s: %s", name, state, account_id, exc)


# What a job's name means for the run record's follow-on phases.
_PHASE_OF_JOB = {"dms": "dms", "user-tally": "tally"}


class CatchUpSettings(WriteAction):
    """Catch up every half hour (0.5) or every N hours, to 168 (catch_up.py); 0 turns it off."""
    every_hours: float = Field(ge=0, le=168, multiple_of=0.5)
    account_id: int | None = None


class ScheduleMigration(StartMigration):
    # ISO time with an offset or Z ("2026-11-03T02:00:00+05:45"); never a bare local time.
    run_at: str


SCHEDULE_POLL_SEC = 30


async def _start_due_runs() -> None:
    busy = {j.get("account_id") for j in job_admission.list_active()}
    due, missed = await _off_loop(scheduled_runs.claim_due, busy)
    if missed:
        log.warning("scheduled runs: %d missed their hour", missed)
    for run in due:
        # The operator who scheduled it, as far as the audit trail goes; the account is the one
        # it was scheduled for, so migrate_start's own account check passes.
        op = Operator(name=f"scheduled by {run['requestedBy']}", role="admin",
                      account_id=run["accountId"], login_id=run["accountId"], is_superadmin=True)
        try:
            p = run["payload"]
            res = await (migrate_delta(StartDelta(**p), op) if p.pop("kind", None) == "delta"
                         else migrate_start(StartMigration(**p), op))
            # A refusal comes back as ok=False, not as an exception: it read "started" (lesson 197).
            got = json.loads(res.body)
            await _off_loop(scheduled_runs.finish, run["id"], bool(got.get("ok")), str(got.get("detail") or ""))
        except HTTPException as exc:
            await _off_loop(scheduled_runs.finish, run["id"], False, f"{exc.status_code}: {exc.detail}")
        except Exception as exc:      # noqa: BLE001 - one bad run must not stop the next
            await _off_loop(scheduled_runs.finish, run["id"], False, repr(exc))


async def _start_due_catch_ups() -> None:
    """Each migration's catch-up when it is due (catch_up.py): through the Delta endpoint as the person who set the
    schedule, so it is gated, audited and queued like a click. A due one waits while a job of its account runs."""
    import catch_up
    from api_routes_adminless import migrate_delta
    for aid in await _off_loop(catch_up.due):
        busy = ([j for j in job_admission.list_active() if j.get("account_id") == aid]
                or await _off_loop(job_queue.waiting, aid))
        if busy:
            await _off_loop(catch_up.note, aid, "waiting: a job of this account is running")
            continue
        s = await _off_loop(catch_up.state, aid)
        op = Operator(name=f"catch-up schedule set by {s['setBy']}", role="admin",
                      account_id=aid, login_id=aid, is_superadmin=True)
        body = StartDelta(reason=f"scheduled catch-up, {catch_up.words(s['everyHours'])}", services=["all"],
                          mail_mode="split", catch_up=True, account_id=aid)
        try:
            res = await migrate_delta(body, op)
            got = json.loads(res.body)
            await _off_loop(catch_up.note, aid, ("started: " if got.get("ok") else "not started: ")
                            + str(got.get("detail") or ""), bool(got.get("ok")))
        except HTTPException as exc:
            await _off_loop(catch_up.note, aid, f"not started: {exc.status_code}: {exc.detail}")
        except Exception as exc:      # noqa: BLE001 - one account's failure must not stop the next
            await _off_loop(catch_up.note, aid, f"not started: {exc!r}")


async def _start_what_is_due() -> None:
    """Nothing starts while this server cannot reach Google: a run set for a time was refused and lost, and a catch-up
    started 90 seconds into a Wi-Fi drop failed (infinexcreation.com, 31 Dec 2026, lesson 220). The next round asks again."""
    import start_checks
    if (await _off_loop(start_checks.check_network))["ok"]:
        await _start_due_runs()
        await _start_due_catch_ups()
        return
    import catch_up
    for aid in await _off_loop(catch_up.due):
        await _off_loop(catch_up.note, aid, "waiting: this server cannot reach Google")


async def _scheduled_runs_loop() -> None:
    while True:
        try:
            await asyncio.sleep(SCHEDULE_POLL_SEC)
            await _start_what_is_due()
        except asyncio.CancelledError:
            raise
        except Exception as exc:      # noqa: BLE001 - the loop must outlive a bad pass
            log.warning("scheduled-run sweep failed: %r", exc)


import api_routes_write  # noqa: E402,F401 -- registers its routes here, in the original order
from api_routes_write import (
    migrate_start,  # noqa: F401
    one_to_one_status,  # noqa: F401
    repair_policy,  # noqa: F401
    set_repair_policy,  # noqa: F401
    parity_gate_view,  # noqa: F401
    known_issues_view,  # noqa: F401
    known_issue_users,  # noqa: F401
    migration_checks_view,  # noqa: F401
    one_to_one_run,  # noqa: F401
    one_to_one_tenant,  # noqa: F401
    one_to_one_tenant_run,  # noqa: F401
    tally_status,  # noqa: F401
    dms_per_user,  # noqa: F401
    dms_start,  # noqa: F401
    tally_run,  # noqa: F401
    copy_safety_start,  # noqa: F401
    copy_safety_latest,  # noqa: F401
    move_probe_run,  # noqa: F401
    move_probe_latest,  # noqa: F401
    mirror_status,  # noqa: F401
    mirror_migrations,  # noqa: F401
    mirror_settings,  # noqa: F401
    mirror_run,  # noqa: F401
    mirror_deletions,  # noqa: F401
    run_phases_view,  # noqa: F401
    history,  # noqa: F401
    quick_latest,  # noqa: F401
    quick_latest_markdown,  # noqa: F401
    schedule_add,  # noqa: F401
    catch_up_view,  # noqa: F401
    catch_up_set,  # noqa: F401
    schedule_list,  # noqa: F401
    schedule_cancel,  # noqa: F401
)  # noqa: E402


# ---- Drive in batches under Google's daily copy limit (cap_schedule.py decides; this starts and stops) -------------
CAP_SCHEDULE_SEC = int(os.getenv("CAP_SCHEDULE_SEC", "60"))      # 0 switches the scheduler off


def _cap_signal(aid: int, pid: int, force: bool, why: str) -> None:
    """The scheduler's own Stop: the same cooperative SIGINT an operator's Stop sends (SIGKILL when forced), audited under
    an action run_watch reads as a Stop -- so the run is recorded STOPPED, never crashed."""
    action = cpdb.begin_action("system", "system", "cap-schedule.force-stop" if force else "cap-schedule.stop", why,
                               str(pid), {"pid": pid}, None, aid)
    try:
        os.kill(pid, 9 if force else 2)
        job_admission.note_stop(pid)
        cpdb.finish_action(action, "OK", f"{'SIGKILL' if force else 'SIGINT'} -> {pid}")
    except ProcessLookupError:
        cpdb.finish_action(action, "OK", f"{pid} had already exited")


def _cap_schedule_ticks() -> list[tuple[int, str, dict]]:
    """One look at every account that has a plan. Stops are carried out here; a start is returned for the async side,
    because starting a migration is the same gated call a click makes."""
    import cap_schedule
    import job_queue
    import run_watch
    from datetime import datetime, timezone
    from db import MigrationDB
    out = []
    for acct in accounts_auth.list_accounts():
        aid = acct.get("id") if isinstance(acct, dict) else acct
        path = _account_db_path(aid)
        if not path or not os.path.isfile(path):
            continue
        if not cap_schedule.has_plan(path):
            # No plan: a run is never batched up front. Only Google's limit showing across the tenant makes one.
            live = [j for j in _account_jobs(aid) if j.get("job_name") in cap_schedule.RUN_JOBS]
            if not (cap_schedule.AUTO and live):
                continue
            d = MigrationDB(path)
            try:
                act = cap_schedule.auto_plan(d, live, datetime.now(timezone.utc))
                if act["do"] == "stop":
                    for pid in act["pids"]:
                        _cap_signal(aid, pid, False, act["why"])
                    log.warning("cap schedule, account %s: %s", aid, act["why"])
            finally:
                d.close()
            continue
        d = MigrationDB(path)
        try:
            queued = any(w.get("job_name") in cap_schedule.RUN_JOBS for w in job_queue.waiting(aid))
            import verification_repairs
            act = cap_schedule.tick(
                d, _account_jobs(aid), datetime.now(timezone.utc),
                lambda b: bool(b.get("pid") and run_watch.stopped_by(b["pid"], b.get("started_at"))), queued,
                verification_repairs.deploy_pending())
            if act["do"] in ("stop", "force_stop"):
                for pid in act["pids"]:
                    _cap_signal(aid, pid, act["do"] == "force_stop", act.get("why", "still running after a Stop"))
                log.warning("cap schedule, account %s: %s", aid, act.get("why") or "force stop")
            elif act["do"] == "start":
                out.append((aid, path, act["batch"], cap_schedule.options(d)))
        finally:
            d.close()
    return out


async def _cap_start_batch(aid: int, path: str, batch: dict, opts: dict) -> None:
    import cap_schedule
    import json as _json
    from db import MigrationDB
    users = _json.loads(batch["users"])
    op = Operator(name="Daily-limit schedule", role="admin", account_id=aid, login_id=aid, is_superadmin=True)
    why = None
    try:
        services = _json.loads(batch.get("services") or '["drive"]')
        if services == [cap_schedule.LINK_REWRITE]:
            # Mail the DMS delivered: rewrite only what links to files that have all landed (nothing half-rewritten).
            argv = [PY, "dms_link_rewrite.py", "--account-id", str(aid), "--apply", "--complete-only"]
            for u in users:
                argv += ["--user", u]
            ok, detail = _run_admitted(argv, aid, "link-rewrite")
            if not ok:
                raise HTTPException(409, detail)
            d = MigrationDB(path)
            try:
                m = re.search(r"pid (\d+)", detail)
                cap_schedule.mark_started(d, batch["id"], int(m.group(1)) if m else None)
            finally:
                d.close()
            log.info("cap schedule, account %s: link rewrite for %d users started (%s)", aid, len(users), detail[:120])
            return
        if cap_schedule.is_sleep_work(batch):
            # Contacts/tasks need no copy allowance; Gmail's settings ride along (mail_mode "dms" moves no mail), and no DMS follows.
            body = StartMigration(
                reason=f"Daily-limit schedule: {'/'.join(services)} for {len(users)} finished users while Drive sleeps",
                services=services, users=users, account_id=aid, dry_run=False, dms_after=False, mail_mode="dms",
                transfer_mode="server_side", user_workers=opts.get("user_workers"))
        else:
            body = StartMigration(
                reason=f"Daily-limit schedule: Drive-only {batch['name']} ({len(users)} users); try {batch['tries'] + 1}",
                services=["drive"], users=users, account_id=aid, dry_run=False, dms_after=False,
                transfer_mode="server_side", user_workers=opts.get("user_workers"),
                drive_file_workers=opts.get("drive_file_workers"))
        res = await migrate_start(body, op)
        detail = res.body.decode() if hasattr(res, "body") else str(res)
        m = re.search(r"pid (\d+)", detail)
        d = MigrationDB(path)
        try:
            cap_schedule.mark_started(d, batch["id"], int(m.group(1)) if m else None)
        finally:
            d.close()
        log.info("cap schedule, account %s: %s started (%s)", aid, batch["name"], detail[:120])
        return
    except HTTPException as exc:
        why = f"{exc.status_code}: {exc.detail}"
    except Exception as exc:      # noqa: BLE001 - one bad start must not stop the next account's
        why = repr(exc)
    d = MigrationDB(path)
    try:
        cap_schedule.start_failed(d, batch["id"], why)
    finally:
        d.close()
    log.warning("cap schedule, account %s: %s did not start: %s", aid, batch["name"], why)


async def _cap_schedule_loop() -> None:
    if CAP_SCHEDULE_SEC <= 0:
        return
    while True:
        try:
            await asyncio.sleep(CAP_SCHEDULE_SEC)
            for aid, path, batch, opts in await _off_loop(_cap_schedule_ticks):
                await _cap_start_batch(aid, path, batch, opts)
        except asyncio.CancelledError:
            raise
        except Exception as exc:      # noqa: BLE001 - the loop must outlive a bad pass
            log.warning("cap schedule sweep failed: %r", exc)


# -- The client's WhatsApp update, on request (client_update.py; operator, 11 Dec 2026) -----------------------
# Meta calls these without a Bitport session: the GET is its verify handshake (WHATSAPP_VERIFY_TOKEN), and every
# POST is signed with the app secret (X-Hub-Signature-256), checked before anything is read. Only a "STATUS" from a
# number in an account's root-only recipients file is answered, and only with that account's update.
def _whatsapp_env() -> dict:
    import client_update
    try:
        return client_update._env()
    except OSError:
        return {}


import api_routes_cap_batches  # noqa: E402,F401 -- registers its routes here, in the original order
from api_routes_cap_batches import (
    whatsapp_verify,  # noqa: F401
    whatsapp_inbound,  # noqa: F401
)  # noqa: E402


# --- Adminless source: each user signs in once (user_signin.py) -------------------------------------------------
# The two sign-in routes are the only public ones here: they carry no session, start Google's own sign-in, and keep a
# token only for an address of the account's source domain that allowed every permission (user_signin.finish).
import urllib.parse
import client_report
from config import BY_HAND, FORM_MIME, Settings  # noqa: F401 -- used by its split-out modules (core.X) and by tests

_SIGNIN_PENDING: dict[str, tuple[int, str]] = {}   # ponytail: in-process; a sign-in begun before an API restart is opened again


def _signin_page(title: str, body: str, code: int = 200):
    from fastapi.responses import HTMLResponse
    import user_signin
    return HTMLResponse(user_signin._page(title, body).decode(), status_code=code,
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def _local_host(url_or_host: str) -> bool:
    host = urllib.parse.urlsplit(url_or_host if "//" in url_or_host else "//" + url_or_host).hostname or ""
    return host in ("localhost", "127.0.0.1", "::1")


class ClientLinkAction(WriteAction):
    account_id: int | None = None


class CapScheduleAction(WriteAction):
    account_id: int | None = None
    action: Literal["plan", "pause", "resume", "clear"]
    daily_gb: float | None = Field(default=None, gt=0, le=5000)
    users: list[str] = []                  # plan: default = every user not DONE
    user_workers: int | None = Field(default=None, ge=1, le=64)
    drive_file_workers: int | None = Field(default=None, ge=1, le=16)
    wait_for_window: bool = True           # plan: if the last 24 h already used the allowance, start when it is back
    sleep_services: list[Literal["contacts", "tasks", "link_rewrite"]] = []     # plan: work for finished users while Drive sleeps at the limit


class StartFinalChecks(WriteAction):
    account_id: int | None = None


_TRIM_HEADER = "Trimming filler back to each account"


def _trim_status(account_id: int) -> dict:
    """The latest trim run as its own log says it: what mode, how far along,
    which accounts had filler to remove, and the summary once it has one.
    Read from the transcript and the admission table, never estimated."""
    lines = _job_log_lines(account_id, ("trim-filler",), 400_000)
    starts = [i for i, l in enumerate(lines) if _TRIM_HEADER in l]
    run = lines[starts[-1]:] if starts else []
    live = any(j.get("job_name") == "trim-filler" and j.get("account_id") == account_id
               and job_admission.is_live(j) for j in job_admission.list_active())
    done = total = 0
    for l in run:
        m = re.search(r"\[(\d+)/(\d+)\]", l)
        if m:
            done, total = int(m.group(1)), int(m.group(2))
    affected = [l.strip() for l in run
                if re.search(r"(would delete|deleted) ([1-9][\d,]*) filler", l)]
    return {"hasRun": bool(run), "running": live,
            "mode": ("apply" if run and "DELETING" in run[0] else "preview") if run else None,
            "done": done, "total": total, "affected": affected[-50:],
            "summary": next((l.strip() for l in reversed(run) if "account(s) over their share" in l), None),
            "lines": [l for l in run if l.strip()][-40:]}


def _repair_runs_as_jobs(account_id: int, run_id: int | None = None) -> list[dict]:
    """An account's Repair runs, shaped like the Jobs page's finished runs. A repair is a
    thread in this process and writes no job archive, so it was on no list once it
    ended (live, 2026-10-23); its record is repair_runs, and its output its summary."""
    path = _account_db_path(account_id)
    if not path or not os.path.isfile(path):
        return []

    def epoch(t):
        try:
            return _dt.datetime.strptime(t, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc).timestamp()
        except (TypeError, ValueError):
            return None
    try:
        with cpdb.ro(path) as conn:
            q = "SELECT id, started_at, finished_at, summary, error FROM repair_runs"
            rows = conn.execute(q + (" WHERE id=?" if run_id else " ORDER BY id DESC LIMIT 50"),
                                (run_id,) if run_id else ()).fetchall()
    except sqlite3.OperationalError:          # a ledger from before repair_runs
        return []
    out = []
    for r in rows:
        if not r["finished_at"]:
            continue                          # still running: listed as running, not here
        started, finished = epoch(r["started_at"]), epoch(r["finished_at"])
        lines = [x for x in (r["summary"] or "").split("; ") if x] + (
            ["error: " + r["error"]] if r["error"] else [])
        out.append({"runId": f"repair-{r['id']}", "name": "repair", "rc": 1 if r["error"] else 0,
                    "started": started, "finished": finished,
                    "elapsed": (finished - started) if started and finished else None,
                    "lineCount": len(lines), "fromTranscript": False, "retryable": False,
                    "lines": lines})
    return out


def _completed_across(account_ids: list[int] | None) -> list[dict]:
    """Finished runs, newest first, each labelled with the account and tenant it
    belongs to. `None` means every account that has any record.

    webui.completed_jobs reads one account's archive; this is the same read, over
    more of them. Running jobs were already listed across accounts (that is what
    the header chip shows), so a job an operator watched running for twelve hours
    fell out of view the moment it FINISHED -- it was in another account's list.
    """
    import webui
    root = os.path.dirname(os.path.dirname(webui.job_result_path(0, "x")))
    if account_ids is None:
        try:
            account_ids = sorted(int(n) for n in os.listdir(root) if n.isdigit())
        except OSError:
            account_ids = []
    rows: list[dict] = []
    for aid in account_ids:
        try:
            from config import Settings
            st = Settings(account_id=aid)
            src, tgt = st.source_domain or None, st.target_domain or None
        except Exception:      # noqa: BLE001 - an account with no tenant config still has a history
            src = tgt = None
        for r in webui.completed_jobs(aid):
            rows.append({**r, "accountId": aid, "sourceDomain": src, "targetDomain": tgt})
        for r in _repair_runs_as_jobs(aid):
            r = {k: v for k, v in r.items() if k != "lines"}
            rows.append({**r, "accountId": aid, "sourceDomain": src, "targetDomain": tgt})
    rows.sort(key=lambda r: r.get("finished") or 0, reverse=True)
    return rows[:300]


import api_routes_adminless  # noqa: E402,F401 -- registers its routes here, in the original order
from api_routes_adminless import (
    user_signin_start,  # noqa: F401
    user_signin_callback,  # noqa: F401
    adminless_signins,  # noqa: F401
    adminless_client,  # noqa: F401
    migration_status,  # noqa: F401
    cap_schedule_view,  # noqa: F401
    cap_schedule_run,  # noqa: F401
    final_checks_start,  # noqa: F401
    migrate_delta,  # noqa: F401
    seed_trim_filler,  # noqa: F401
    seed_trim_filler_status,  # noqa: F401
    jobs_completed,  # noqa: F401
    jobs_history,  # noqa: F401
    job_stop,  # noqa: F401
    retry_item,  # noqa: F401
    revert_public,  # noqa: F401
)  # noqa: E402


# ======================================================================
# Heartbeat -- each node self-reports.
# ======================================================================
class Heartbeat(BaseModel):
    node_id: str
    # What the machine is, alongside how busy it is. All optional: an older
    # node sends none of them, and a node that cannot measure one sends that
    # one as null rather than inventing a zero -- upsert_node already treats
    # None as "no reading" and leaves the stored value alone.
    cpu_cores: int | None = None
    ram_gb: float | None = None
    disk_gb: float | None = None
    platform: str | None = None
    hostname: str | None = None
    location: str | None = None
    code_commit: str | None = None
    cpu_pct: float | None = None
    ram_pct: float | None = None
    disk_pct: float | None = None
    active_job: str | None = None
    job_pid: int | None = None
    transfer_mode: str | None = None
    # A helper node running seed_sandbox.py directly (outside main.py, so
    # active_job alone cannot describe it) -- parsed from its own "still
    # seeding: X/Y users done ... (Z in flight), R req/s, N retried" line.
    seed_domain: str | None = None
    seed_users_done: int | None = None
    seed_users_total: int | None = None
    seed_in_flight: int | None = None
    seed_req_per_sec: float | None = None
    seed_retried_pct: float | None = None
    seed_last_failure: str | None = None


def _provision_log_path(tenant: str, account_id: int | None) -> str:
    from webui import job_log_path
    current = job_log_path(account_id, "provision-users")
    if os.path.isfile(current):
        return current
    d = os.path.join(HERE, "logs") if account_id is None else os.path.join(HERE, "logs", str(account_id))
    return os.path.join(d, f"provision-{tenant}.log")


# Matches provision.py's own log lines exactly (`log.info("created %s", email)`
# and the "could not create" warning), so the progress bar can never drift
# from what the CLI itself considers done -- there is no second parser to
# fall out of sync with a wording change in provision.py.
_PROVISION_CREATED_RE = re.compile(r"provision:\s+created\s+(\S+)")
_PROVISION_EXISTS_ERR_RE = re.compile(r"could not create (\S+)")

# provision.report() prints SECTIONS, not one line per account:
#
#     Created 3 account(s):
#         alice@target...
#             password: <secret>
#     Already existed, left untouched (1):
#         info@target...
#     Failed (1):
#         bob@target...: <error>
#
# The two regexes above match none of that -- which is why `created` read 0
# on runs that had just created accounts, and why the panel could only ever
# show a count of zero next to somebody else's denominator.
_PROVISION_SECTIONS = (
    (re.compile(r"^\s*(?:Created|Would create)\s+\d+\s+account", re.I), "created"),
    (re.compile(r"^\s*Already existed", re.I), "existing"),
    (re.compile(r"^\s*Failed\s*\(", re.I), "failed"),
)
_PROVISION_EMAIL_RE = re.compile(r"^\s{2,}([^\s:]+@[^\s:]+)\s*:?\s*(.*)$")
# Never leaves this process. provision.py prints each new account's password
# once, by design ("shown once and not stored anywhere") -- but that log is
# read by an HTTP endpoint, so anything echoing raw lines would put a live
# credential in a browser response and in whatever caches it.
_PROVISION_SECRET_RE = re.compile(r"password\s*:", re.I)


def _parse_provision_log(lines: list[str]) -> dict:
    """Per-account state from provision-users' own output.

    Section-aware because the output is section-shaped; emails are indented
    under whichever header last appeared. Returns the accounts themselves,
    not just totals, so the UI can show which addresses are being created
    rather than a bare fraction.
    """
    section = ""
    users: list[dict] = []
    seen: set[str] = set()
    for raw in lines:
        line = raw.rstrip()
        for pattern, name in _PROVISION_SECTIONS:
            if pattern.match(line):
                section = name
                break
        else:
            if not section or _PROVISION_SECRET_RE.search(line):
                continue
            m = _PROVISION_EMAIL_RE.match(line)
            if not m:
                continue
            email, detail = m.group(1), m.group(2).strip()
            if email in seen:
                continue
            seen.add(email)
            users.append({"email": email, "state": section,
                          "detail": detail[:160]})
    return {
        "users": users,
        "created": sum(1 for u in users if u["state"] == "created"),
        "existing": sum(1 for u in users if u["state"] == "existing"),
        "failed": sum(1 for u in users if u["state"] == "failed"),
    }


class ExperimentAction(WriteAction):
    account_id: int | None = None


_EXPERIMENT_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


def _experiment_dir(name: str) -> str:
    if not _EXPERIMENT_NAME.match(name or ""):
        raise HTTPException(400, "an experiment name is 1-40 lowercase letters, digits or dashes")
    return os.path.join(HERE, "logs", "experiments", name)


@app.post("/api/v2/benchmark/start")
async def benchmark_start(body: StartBenchmark, op: Operator = Depends(operator)):
    """
    Launch benchmark_run.py detached, so it survives this request, a browser
    close, and an api_server restart -- the run takes hours and must not be
    tied to the lifetime of an HTTP connection or a laptop lid.

    Guarded harder than the other writes because it WIPES THE TARGET TENANT:
    RBAC + Reason Code (as everything) + a typed domain that must match
    TARGET_DOMAIN, which reset_target.py then re-checks independently.
    """
    from benchmark_run import benchmark_scope

    account_id = _resolve_account(body, op)
    scoped_env = None

    def _validate(_op: Operator) -> None:
        nonlocal scoped_env
        try:
            _, scoped_env = benchmark_scope(account_id, body.confirm_domain)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    # No ceiling of 4 here any more. Its reason -- "the account is already at
    # Google's 3 writes/sec ceiling at 4" -- assumed ~1.33 s per file; the
    # measured figure is 2.47 s (resources.MIGRATE_FILE_SECONDS), which puts
    # the saturation point near 7. Measuring above it is the point of the
    # benchmark; StartBenchmark's own le=16 still bounds it.

    def _launch() -> tuple[bool, str]:
        argv = [PY, "benchmark_run.py", "--label", body.label,
                "--confirm-domain", body.confirm_domain,
                "--services", body.services, "--yes", *_account_argv(account_id)]
        if body.skip_wipe:
            argv.append("--skip-wipe")
        env = scoped_env if scoped_env is not None else dict(os.environ)
        env["DRIVE_FILE_WORKERS"] = str(body.drive_file_workers)
        env["DRIVE_WRITE_QPS"] = str(body.drive_write_qps)
        log = os.path.join(HERE, f"benchmark-{body.label}.log")
        with open(log, "wb") as fh:
            proc = subprocess.Popen(argv, cwd=HERE, stdout=fh, stderr=fh,
                                    stdin=subprocess.DEVNULL, env=env,
                                    start_new_session=True)
        return True, (f"benchmark {body.label} started pid {proc.pid} "
                      f"(W={body.drive_file_workers}, qps={body.drive_write_qps}) "
                      f"-> {log}")

    return await _gated(op, "benchmark.start", body, body.label, _launch, extra_check=_validate)


# Phases in the order benchmark_run.py runs them, each identified by the
# subprocess it shells out to. Derived from the process table rather than by
# parsing the benchmark's stdout: stdout goes wherever the launcher redirected
# it, which the server does not know and must not have to guess.
_BENCH_PHASES = [
    ("wipe", "reset_target.py", "Emptying the target tenant"),
    ("ledger", "reset_drive_ledger.py", "Resetting the Drive ledger"),
    ("migrate", "main.py", "Migrating"),
    ("audit", "acl_audit.py", "Auditing ACL fidelity"),
]


def _etime_seconds(etime: str) -> int:
    """ps etime is [[DD-]HH:]MM:SS -- parsed rather than shown raw so the UI
    can render a rate."""
    days, _, rest = etime.strip().rpartition("-")
    parts = [int(p) for p in rest.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    total = parts[0] * 3600 + parts[1] * 60 + parts[2]
    return total + (int(days) * 86400 if days else 0)


def ab_view(progress_path: str, results_path: str, now: float | None = None) -> dict:
    """The controlled A/B (ab_transfer.py): live progress, a real ETA, and the ranked results.

    The ETA exists because this run's total is known before it starts (arms = transfer modes x
    mail modes), unlike benchmark_run.py's open-ended walk. It is mean(finished arms) for the
    arms still to go, less what the current one has already used -- and absent until one arm
    has finished, because one measurement is the least a mean can be made of.
    """
    now = time.time() if now is None else now
    out: dict = {"running": False, "progress": None, "results": None, "ranking": []}
    try:
        with open(progress_path) as fh:
            p = json.load(fh)
    except (OSError, ValueError):
        p = None
    if p:
        alive = False
        if p.get("running") and p.get("pid"):
            try:
                os.kill(int(p["pid"]), 0)
                alive = True
            except (OSError, ValueError):
                alive = False        # a hard kill leaves running=true behind
        durations = [d for d in (p.get("durations") or []) if isinstance(d, (int, float))]
        total, done = int(p.get("total") or 0), int(p.get("done") or 0)
        eta = None
        if alive and p.get("parallel") and p.get("phase") == "side by side":
            pass        # arms overlap, so a mean of their durations says nothing about the finish
        elif alive and durations and total > done:
            mean = sum(durations) / len(durations)
            used = max(0.0, now - float(p.get("armStartedAt") or now))
            eta = round(max(mean - used, 0.0) + mean * (total - done - 1))
        out["running"] = alive
        out["progress"] = {**{k: p.get(k) for k in ("startedAt", "finishedAt", "updatedAt", "current",
                                                      "users", "corpus", "total", "done", "error")},
                           "alive": alive, "etaSeconds": eta, "armsFinished": len(durations),
                           "meanArmSeconds": round(sum(durations) / len(durations)) if durations else None,
                           "arms": p.get("arms") or [], "phase": p.get("phase"),
                           "skipped": p.get("skipped") or [],
                           "etaNote": None if eta is not None else (
                               "arms run side by side; the slowest sets the finish, then the leader is re-timed alone"
                               if alive and p.get("parallel") and p.get("phase") == "side by side" else
                               "no estimate until one arm has finished" if alive else None)}
    try:
        with open(results_path) as fh:
            res = json.load(fh)
    except (OSError, ValueError):
        res = None
    if res:
        runs = res.get("runs") or []
        out["results"] = {"source": res.get("source"), "runs": runs}
        # Fast only counts if it also finished clean. A Drive-only arm has no 1:1 verdict, so it
        # is "clean" when nothing failed and the target kept every file it was compared on.
        def clean(r):
            if "clean" in r and r.get("mailMode"):
                return bool(r["clean"])
            f = r.get("fidelity") or {}
            return r.get("exit") == 0 and not r.get("failed") and not f.get("missing_on_target")
        out["ranking"] = sorted(
            ({"arm": r["mode"] + (" + " + r["mailMode"] if r.get("mailMode") else ""),
              "mode": r["mode"], "mailMode": r.get("mailMode"),
              "seconds": r.get("seconds"), "failed": r.get("failed"), "clean": clean(r),
              "timing": r.get("timing"), "contendedSeconds": r.get("contendedSeconds"),
              "corpus": r.get("corpus"), "_key": _ab_rank_key(r),
              **ab_errors(r),
              "verdicts": r.get("verdicts") or {},
              "differences": r.get("differences") or {}, "dms": r.get("dms")} for r in runs),
            key=lambda a: a.pop("_key"))
        best = next((a for a in out["ranking"] if a["judged"] and a["mailMode"]), None)
        out["best"] = best and {k: best.get(k) for k in ("arm", "mode", "mailMode", "errors", "seconds",
                                                         "errorsPer1k", "secondsPer100")}
        out["finishedAt"] = (p or {}).get("finishedAt") if not out["running"] else None
        out["skipped"] = res.get("skipped") or []
    return out


def ab_errors(r: dict) -> dict:
    import ab_transfer
    return ab_transfer.arm_errors(r)


def _ab_rank_key(r: dict) -> tuple:
    import ab_transfer
    return ab_transfer.rank_key(r)


AB_RESULTS = os.path.join(HERE, "logs", "ab_results.md.json")


import api_routes_nodes  # noqa: E402,F401 -- registers its routes here, in the original order
from api_routes_nodes import (
    provision_start,  # noqa: F401
    user_profiles_status,  # noqa: F401
    user_profiles_csv,  # noqa: F401
    user_profiles_start,  # noqa: F401
    provision_status,  # noqa: F401
    identities_auto_map,  # noqa: F401
    experiment_start,  # noqa: F401
    experiment_digest,  # noqa: F401
    experiments,  # noqa: F401
    identities_status,  # noqa: F401
    benchmark_results,  # noqa: F401
    benchmark_running,  # noqa: F401
    benchmark_ab,  # noqa: F401
)  # noqa: E402


# ======================================================================
# AI diagnostics
#
# Read-only and advisory. It reads the ledger, the process table and the
# run log, and returns prose. Nothing it says gates a migration or triggers
# an action -- an LLM that can be wrong is fine as a reader and
# unacceptable as a control, so there is deliberately no endpoint here that
# lets it *do* anything.
# ======================================================================
def _env_path() -> str:
    return os.path.join(HERE, "env.sh")


def _groq_key() -> str:
    # Same env.sh entry webui.py's own panel uses, so a key saved in either
    # UI works in both rather than the two disagreeing about whether one is
    # configured.
    return ai_diagnostics.read_key(_env_path())


# This server and webui.py both write logs beside the migration's, and both
# get touched on every restart -- so a plain "newest .log" picked
# api_server.log, which describes the dashboard rather than the migration
# the dashboard is for. Infrastructure logs are excluded by name.
_INFRA_LOGS = {"api_server.log", "webui.log", "tunnel.log", "fleet_agent.log"}


def _newest_log() -> str | None:
    """The newest log that is actually about a migration."""
    candidates: list[tuple[float, str]] = []
    for d in (os.path.join(HERE, "logs"), os.path.join(HERE, "benchmarks"), HERE):
        if not os.path.isdir(d):
            continue
        for name in os.listdir(d):
            if not name.endswith(".log") or name in _INFRA_LOGS:
                continue
            p = os.path.join(d, name)
            try:
                candidates.append((os.path.getmtime(p), p))
            except OSError:
                continue
    return max(candidates)[1] if candidates else None


class SaveAiKey(WriteAction):
    # exclude=True: same reasoning as StartFullSetup.admin_password below --
    # _gated() logs body.model_dump() into operator_actions_log
    # unconditionally, and that table is readable by any viewer via
    # GET /api/v2/actions. Pre-existing bug, found while fixing the newer
    # one: this key has been going into that log in plaintext since the AI
    # diagnostics panel shipped.
    key: str = Field(min_length=10, exclude=True)


class AnalyzeRequest(BaseModel):
    prompt: str = ""
    since_iso: str | None = None


# ======================================================================
# Coverage audit
#
# "Which supported data types does the source actually have" -- read-only
# against Drive/Gmail/Calendar/Chat/People/Tasks, but slow (a full per-user
# scan) and users tend to run it right after a seed, so it is launched
# detached like a benchmark rather than blocked on a single HTTP request.
# ======================================================================
class StartCoverage(WriteAction):
    """Not destructive, but it does make a real API call per user per
    service, so it goes through the same gate as everything else here --
    an operator running it against the wrong tenant should still be able to
    say why later."""


def _coverage_log_dir() -> str:
    d = os.path.join(HERE, "logs")
    os.makedirs(d, exist_ok=True)
    return d


# ======================================================================
# DWD scope status
#
# Read-only, no browser involved -- this is verify_scopes.py's functional
# check (mint a token per scope), which is the only real answer to "is
# this granted" since Google exposes no API to read a delegation entry.
# The automation itself (dwd_helper.py) needs a local display and cannot
# run on this headless host; this endpoint tells the UI whether it is
# needed at all.
# ======================================================================


import api_routes_checks  # noqa: E402,F401 -- registers its routes here, in the original order
from api_routes_checks import (
    ai_status,  # noqa: F401
    ai_save_key,  # noqa: F401
    ai_context,  # noqa: F401
    ai_analyze,  # noqa: F401
    coverage_start,  # noqa: F401
    coverage_status,  # noqa: F401
    dwd_status,  # noqa: F401
)  # noqa: E402


# ======================================================================
# Cloud provisioning
#
# Creates projects, enables APIs, makes service accounts and keys. Runs
# detached and streams its progress to a JSON file, because it takes
# minutes (project creation alone is a long-poll) and a browser tab must
# not be what holds it open.
#
# Deliberately NOT a "wipe" style action, but still gated: it creates
# billable Cloud resources under the operator's organisation and writes
# credential files to disk.
# ======================================================================
class StartProvisionGcp(WriteAction):
    source_domain: str = Field(min_length=3)
    target_domain: str = Field(min_length=3)
    org_id: str = ""
    dry_run: bool = True
    force: bool = False


def _gcp_state_path(account_id: int | None) -> str:
    # None -> unchanged legacy path (logs/gcp-provision.json). Set -> its
    # own subdirectory, so two accounts provisioning at once never share a
    # state file -- the collision the fixed-path version of this had.
    d = os.path.join(HERE, "logs") if account_id is None \
        else os.path.join(HERE, "logs", str(account_id))
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "gcp-provision.json")


class StartFullSetup(WriteAction):
    """Password is passed straight to the subprocess environment and never
    logged, written to migration.db, or echoed back in any response --
    consumed once by dwd_helper's sign-in fill and dropped."""
    side: Literal["source", "target"]
    domain: str = Field(min_length=3)
    admin_email: str = Field(min_length=3)
    # exclude=True, not merely "don't print it": _gated() logs
    # body.model_dump() into operator_actions_log.params_json UNCONDITIONALLY,
    # on every write endpoint, including the REFUSED path -- and that table
    # is read by GET /api/v2/actions with no role gate beyond being an
    # authenticated operator. Without this the Workspace admin's password
    # would sit in plaintext, readable by any viewer, forever (the log is
    # append-only). Schema-level exclusion means every current and future
    # caller of _gated is protected automatically, not just this handler.
    admin_password: str = Field(min_length=1, exclude=True)
    org_id: str = ""
    # Whose tenant this sets up. None means the caller's own; a superadmin
    # may name another, which is the only way to grant delegation for a
    # client id that belongs to an account they are not signed in as.
    account_id: int | None = None
    dry_run: bool = True
    seed: bool = False
    seed_scale: str = "small"
    create_users: bool = False
    provision_users: bool = False
    # Create a NEW Cloud project even though a key is already on file. Mints
    # a new service account and client ID, so the delegation granted against
    # the OLD client ID stops applying -- this run re-grants it, but a tenant
    # mid-migration must not be re-provisioned. Gated by confirm_domain
    # below, on top of the Reason Code every write already carries.
    reprovision: bool = False
    confirm_domain: str = ""
    # Operator-chosen scope line. Required scopes are unioned back in
    # regardless (see full_setup.run_full_setup): a token request fails
    # WHOLE if any requested scope is ungranted, so deselecting a required
    # one would not narrow the migration, it would break it.
    scopes: list[str] = Field(default_factory=list)
    # Keep this admin login on the server (root-only file) so the automatic teardown
    # can sign in unattended -- the operator's policy, 2026-10-04. Deleted at teardown.
    keep_login: bool = True


def _identity_map_log_path(account_id: int | None) -> str:
    d = os.path.join(HERE, "logs") if account_id is None \
        else os.path.join(HERE, "logs", str(account_id))
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "identity-map.log")


def _full_setup_state_path(side: str, account_id: int | None) -> str:
    d = os.path.join(HERE, "logs") if account_id is None \
        else os.path.join(HERE, "logs", str(account_id))
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"full-setup-{side}.json")


class RestoreKey(WriteAction):
    account_id: int | None = None
    side: Literal["source", "target"]


_SET_ASIDE = re.compile(r"\.(unusable|superseded|bak)-(\d{8}T\d{6}Z)$")


class RedoFullSetup(WriteAction):
    account_id: int | None = None
    side: Literal["source", "target"]


def _full_setup_pid(side: str, account_id: int | None) -> int | None:
    """The running full_setup.py for this side and account, from ps -- nothing else
    records its pid (unlike migrate/delta, which fleet_agent.py's ps scan finds)."""
    needle = f"--account-id {account_id}" if account_id is not None else "full_setup.py"
    for ln in subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True,
                             text=True).stdout.splitlines():
        if f"full_setup.py --side {side}" in ln and needle in ln and "grep" not in ln:
            parts = ln.split(None, 1)
            return int(parts[0]) if parts and parts[0].isdigit() else None
    return None


class StopFullSetup(WriteAction):
    account_id: int | None = None
    side: Literal["source", "target"]


class FullSetupCode(WriteAction):
    account_id: int | None = None
    side: Literal["source", "target"]
    # exclude=True: kept out of the audit log like a password -- it signs gcloud in.
    code: str = Field(min_length=4, max_length=512, pattern=r"^[A-Za-z0-9/_.~+=-]+$",
                      exclude=True)


class FullSetupNotice(WriteAction):
    account_id: int | None = None
    side: Literal["source", "target"]
    request_id: str = Field(pattern=r"^[a-f0-9]{48}$")
    notice_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    decision: Literal["approve", "decline"]


# ======================================================================
# GCP / DWD teardown -- the reverse of full-setup. Superadmin-only: this
# deletes real infrastructure (a GCP project, soft-deleted but real) and
# revokes a real, non-undoable Admin Console grant. Not something a
# regular SaaS client should ever be able to fire against another
# tenant's project by guessing an id.
# ======================================================================
def _key_in_use(project: str, client_id: str) -> str:
    """Which configured tenant still uses this project or client, or "". The same
    question the automatic teardown asks (lifecycle.key_in_use), so they agree."""
    import lifecycle
    return lifecycle.key_in_use(project, client_id)


def _teardown_side(project: str, client_id: str, admin_email: str, admin_password: str) -> dict:
    """One side of an automatic teardown (lifecycle.sweep): teardown_tenant.py, the same
    script GCP Teardown runs, waited for. The password goes in the child's environment
    only, never argv."""
    argv = [PY, "teardown_tenant.py", "--admin", admin_email, "--json"]
    if project:
        argv += ["--project", project]
    if client_id:
        argv += ["--client-id", client_id]
    env = dict(os.environ, DWD_PASSWORD=admin_password)
    try:
        p = subprocess.run(argv, cwd=HERE, env=env, capture_output=True, text=True,
                           timeout=1800, stdin=subprocess.DEVNULL)
        res = json.loads(p.stdout or "{}")
    except (subprocess.TimeoutExpired, ValueError) as exc:
        return {"ok": False, "detail": f"teardown did not finish: {exc}"[:300]}
    phases = "; ".join(f"{x.get('name')}: {x.get('status')}" for x in res.get("phases") or [])
    return {"ok": bool(res.get("ok")), "detail": phases or (p.stderr or "")[-300:]}


async def _lifecycle_loop() -> None:
    """The end-of-life policy, once an hour (lifecycle.sweep)."""
    import lifecycle
    import run_watch

    def busy(aid: int) -> bool:
        return any(j.get("account_id") == aid for j in job_admission.list_active())
    while True:
        try:
            await asyncio.sleep(LIFECYCLE_POLL_SEC)
            for line in await _off_loop(lifecycle.sweep, busy, _teardown_side):
                log.info("lifecycle: %s", line)
                if "incomplete" in line:
                    # The account id leads the line ("account 7: teardown incomplete ...").
                    aid = int(line.split()[1].rstrip(":")) if line.startswith("account ") else None
                    await _off_loop(lambda: run_watch.open_incident(
                        kind="teardown", title="Automatic teardown incomplete", summary=line,
                        account_id=aid, job_name="teardown", fingerprint=f"teardown-{aid}"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:      # noqa: BLE001 - the loop must outlive a bad pass
            log.warning("lifecycle sweep failed: %r", exc)


OWED_POLL_SEC = int(os.getenv("OWED_GRANTS_POLL_SEC", "3600"))


def _grant_owed_everywhere() -> list[str]:
    """One pass of _owed_grants_loop: every account's owed shares whose colleague now
    has a target account, through the same repair.reapply_owed_grants every run's repair
    uses. An account with nothing owed costs one ledger query."""
    from auth import AuthManager
    from config import Settings  # noqa: F811
    from db import MigrationDB
    import repair
    busy = {j.get("account_id") for j in job_admission.list_active()}
    out = []
    for acct in accounts_auth.list_accounts():
        aid = acct.get("id") if isinstance(acct, dict) else acct
        t = _REPAIR_THREADS.get(aid)
        path = _account_db_path(aid)
        if aid in busy or (t is not None and t.is_alive()) or not path or not os.path.isfile(path):
            continue            # a run or its repair grants these itself; next pass otherwise
        st = Settings(account_id=aid)
        d = MigrationDB(path)
        try:
            got = repair.reapply_owed_grants(AuthManager(st), d, st, apply=True)
        finally:
            d.close()
        if got.get("granted") or got.get("covered") or got.get("errors"):
            out.append(f"account {aid}: {got.get('granted', 0)} granted, "
                       f"{got.get('covered', 0)} already had access, {len(got.get('errors') or [])} error(s)")
    return out


SOURCE_GUARD_POLL_SEC = int(os.getenv("SOURCE_GUARD_POLL_SEC", "600"))
# With no job of the account run since the last look, nothing of Bitport's can have changed its source, so the
# full read of every source user waits; one a day still runs. The 300 users of a. (lapsed 16 Dec) were read every
# 10 minutes, ~25 minutes a look, holding every user's credentials and clients, while no job had run for days
# (24 Dec 2026, lesson 101). The approved/teardown rules above still decide whether an account is watched at all.
SOURCE_GUARD_IDLE_SEC = int(os.getenv("SOURCE_GUARD_IDLE_SEC", "86400"))


def _ran_since(aid, since: str) -> bool:
    """A job of this account is running, or started or finished after `since` (run_events)."""
    if _account_jobs(aid):
        return True
    import control_plane_db as cpdb
    try:
        with cpdb.ro() as c:
            rows = c.execute("SELECT at FROM run_events WHERE account_id=? ORDER BY id DESC LIMIT 20", (aid,)).fetchall()
    except Exception:      # noqa: BLE001 - unreadable: look, as before
        return True
    t = _audit_instant(since)
    return any(_audit_instant(r[0]) > t for r in rows)


def _guard_idle(aid, last: str | None) -> bool:
    if not last:
        return False
    age = (_dt.datetime.now(_dt.timezone.utc) - _audit_instant(last)).total_seconds()
    return age < SOURCE_GUARD_IDLE_SEC and not _ran_since(aid, last)


def _source_guard_one(aid, force: bool = False) -> dict | None:
    """One source-guard check for one account: a protected source with a baseline, not
    yet approved (or `force`). A change Bitport made opens an incident."""
    import domain_guard
    import lifecycle
    import source_guard
    from auth import AuthManager
    from config import Settings  # noqa: F811
    from db import MigrationDB
    path = _account_db_path(aid)
    if not path or not os.path.isfile(path):
        return None
    if _source_writer_running(aid):
        d = MigrationDB(path)
        try:
            if source_guard.snapshot_taken(d):
                source_guard.note_writer(d, "a seed or wipe of this declared-sandbox source is writing to it")
        except Exception as exc:      # noqa: BLE001 - the note is advice for the next check; standing down holds
            log.warning("source guard: could not note the writer for account %s: %s", aid, exc)
        finally:
            d.close()
        return None
    st = Settings(account_id=aid)
    # Every protected source -- and any source an operator took a baseline of (a
    # declared sandbox under a server-side test is watched the same way).
    if not force and lifecycle.state(aid).get("approved_at"):
        return None
    del domain_guard            # protection no longer decides; the baseline does
    d = MigrationDB(path)
    try:
        if not source_guard.snapshot_taken(d):
            return None
        win = source_guard.writer_window(st.source_domain)
        last = source_guard.last_checked(d)
        if win and win[1] and (not last or _audit_instant(win[1]) > _audit_instant(last)):
            source_guard.note_writer(d, "a seed or wipe ran since the guard's last look")    # read from its mark
        if source_guard.writer_was_last(d):
            # A seed or wipe has just ended: the source's counts moved on purpose, so compare from a fresh count.
            source_guard.snapshot(AuthManager(st), st, d)
            return {"verdict": "REBASELINED", "why": "a source writer (seed or wipe) ended; baseline retaken"}
        if not force and _guard_idle(aid, last):
            return None
        with open(st.source_sa_key, encoding="utf-8") as fh:
            client_id = json.load(fh).get("client_id")
        rep = source_guard.check(AuthManager(st), st, d, client_id)
    finally:
        d.close()
    if rep.get("sourceUnreadable") and not rep.get("wasUnreadable"):     # once, when it lapses; open until read again
        # Lesson 91: designz's old Workspace was suspended for a failed payment, its data due for deletion, with
        # contacts and signatures still on it, and nothing in Bitport said so. This guard only looks at a migration
        # nobody has approved, so whatever is still owed may be on that source.
        import run_watch
        why = next(iter((rep["unread"][0].get("errors") or {}).values()), "") if rep.get("unread") else ""
        run_watch.open_incident(
            kind="source_unreadable", title=f"{st.source_domain} refuses every read",
            summary=f"Every user on {st.source_domain} refused every read ({str(why)[:160]}). Its subscription may "
                    "have lapsed or been suspended, or Bitport's delegation was removed. This migration is not "
                    "approved: anything not yet moved could be lost if Google deletes the data. Check the old "
                    "Workspace's billing in its admin console.",
            account_id=aid, job_name="source-guard", fingerprint=f"source-unreadable:{aid}")
    # Admin-console changes from this tool's addresses are setup's own (a delegation
    # grant, a setting it records and turns back off): listed, but only a change to the
    # source's DATA opens an incident.
    mine = [r for r in (rep.get("auditLog") or {}).get("byBitport") or [] if r.get("app") != "admin"]
    mine += [{"event": c.get("what"), "item": c.get("name")} for c in rep.get("changes") or [] if c.get("byTool")]
    mine += (rep.get("auditLog") or {}).get("byGoogle") or []
    mine += [{"event": c.get("what"), "item": c.get("name")} for c in rep.get("changes") or []
             if str(c.get("by", "")).startswith("Google itself")]
    if mine:
        _stop_account_jobs(aid, f"source guard: {len(mine)} change(s) on {st.source_domain} by Bitport or by "
                                f"Google on its behalf, e.g. {mine[0].get('event')} {mine[0].get('item')!r}")
        import run_watch
        run_watch.open_incident(
            kind="source_changed", title=f"Bitport changed something on {st.source_domain}",
            summary=f"{len(mine)} change(s) from this tool's own addresses in Google's audit log, "
                    f"e.g. {mine[0].get('event')} {mine[0].get('item')!r}",
            account_id=aid, job_name="source-guard", fingerprint=f"source-guard:{aid}")
    return rep


SOURCE_GUARD_ACTIVE_SEC = int(os.getenv("SOURCE_GUARD_ACTIVE_SEC", "120"))   # full recount while a job runs
SOURCE_GUARD_FAST_SEC = int(os.getenv("SOURCE_GUARD_FAST_SEC", "60"))       # audit log while a job runs
_GUARD_LAST: dict = {}          # account -> monotonic time of its last full check
_GUARD_AUDIT_SINCE: dict = {}   # account -> RFC3339 the fast watch has read up to


def _account_jobs(aid) -> list[dict]:
    return [r for r in job_admission.list_active() if r.get("account_id") == aid]


# Jobs that write to the source on purpose. Only a declared sandbox can be seeded or wiped (domain_guard), so while
# one runs the guard stops nothing: a reseed of a. was stopped 90 s in by the guard armed for the dharan rehearsal
# (22 Nov 2026). Retake the baseline before the next migration.
SOURCE_WRITERS = frozenset({"seed", "wipe source"})


def _audit_instant(stamp: str):
    from datetime import datetime, timezone
    t = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


SEED_SEEN_SEC = int(os.getenv("SEED_SEEN_SEC", "4500"))      # a seeder's token lives an hour; it mints again before
_SEED_SEEN: dict = {}        # domain -> (monotonic time asked, answer)


def _seed_seen_elsewhere(st, domain: str) -> bool:
    """A seed of this source running on another machine: Google's token log shows the seed's own key authorising in
    the last SEED_SEEN_SEC. Only for a declared sandbox (only a sandbox can be seeded, and only a sandbox has a seed
    key), so it can never excuse a write to a real source. Asked at most every five minutes."""
    import domain_guard
    import source_guard
    from datetime import datetime, timedelta, timezone
    if domain_guard.is_protected(domain):
        return False
    seed = os.path.join(os.path.dirname(st.source_sa_key or ""), "seed-sa.json")
    if not os.path.isfile(seed):
        return False
    hit = _SEED_SEEN.get(domain)
    if hit and time.monotonic() - hit[0] < 300:
        return hit[1]
    with open(seed, encoding="utf-8") as fh:
        cid = json.load(fh).get("client_id")
    since = (datetime.now(timezone.utc) - timedelta(seconds=SEED_SEEN_SEC)).strftime("%Y-%m-%dT%H:%M:%SZ")
    seen = bool(cid) and source_guard.seed_signed_in(st, cid, since)
    _SEED_SEEN[domain] = (time.monotonic(), seen)
    return seen


def _source_writer_running(aid) -> bool:
    try:
        if any(r.get("job_name") in SOURCE_WRITERS for r in _account_jobs(aid)):
            return True
        # A seed started from the command line (the 300-user seed runs for days as its own service) is not an
        # admitted job, so the guard read its writes as Bitport's and stopped the account's migrations (VM, 28 Nov
        # 2026). Only a declared sandbox can be seeded (seed_sandbox refuses anything else), so this cannot excuse a
        # write to a real source.
        from config import Settings
        st = Settings(account_id=aid)
        domain = (st.source_domain or "").lower()
        if not domain:
            return False
        if _cli_seed_running(domain):
            return True
        return _seed_seen_elsewhere(st, domain)
    except Exception:      # noqa: BLE001 - cannot tell: keep guarding
        return False


def _cli_seed_running(domain: str, ps_output=None) -> bool:
    out = ps_output if ps_output is not None else subprocess.run(
        ["ps", "-eo", "args="], capture_output=True, text=True, timeout=5).stdout
    return any("seed_sandbox.py" in line and f"--confirm-domain {domain}" in line.lower()
               for line in out.splitlines())


SOURCE_GUARD_KILL_AFTER_SEC = 30


def _kill_if_alive(pid: int, aid, why: str) -> None:
    """A cooperative Stop took 40 minutes live; against a source change that is too slow (ported from 5f12f62,
    25 Oct). Still running 30 s after the source guard's SIGINT: SIGKILL it, its shards and its group."""
    time.sleep(SOURCE_GUARD_KILL_AFTER_SEC)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return
    action = cpdb.begin_action("system", "system", "source-guard.kill", why, str(pid), {"pid": pid}, None, aid)
    try:
        subprocess.run(["pkill", "-KILL", "-P", str(pid)], timeout=5)
        try:
            if os.getpgid(pid) == pid:
                os.killpg(pid, 9)
        except OSError:
            pass
        os.kill(pid, 9)
        cpdb.finish_action(action, "OK", f"SIGKILL -> {pid} (alive {SOURCE_GUARD_KILL_AFTER_SEC}s after SIGINT)")
    except ProcessLookupError:
        cpdb.finish_action(action, "OK", f"{pid} exited")


def _stop_account_jobs(aid, why: str) -> int:
    """The source guard's automatic Stop: every running job of this account gets the
    same cooperative SIGINT an operator's Stop sends, recorded as a Stop (never resumed
    as if it had only run out of memory), with an incident saying why."""
    stopped = 0
    for row in _account_jobs(aid):
        pid = row.get("pid")
        if not pid:
            continue
        action = cpdb.begin_action("system", "system", "source-guard.auto-stop", why, str(pid),
                                   {"pid": pid, "job": row.get("job_name")}, None, aid)
        try:
            os.kill(pid, 2)
            job_admission.note_stop(pid)
            cpdb.finish_action(action, "OK", f"SIGINT -> {pid}")
            stopped += 1
            threading.Thread(target=_kill_if_alive, args=(pid, aid, why), daemon=True).start()
        except ProcessLookupError:
            cpdb.finish_action(action, "OK", f"{pid} had already exited")
    import run_watch
    run_watch.open_incident(kind="source_changed", title="Source guard stopped the run",
                            summary=why + (f"; {stopped} job(s) stopped" if stopped else "; nothing was running"),
                            account_id=aid, job_name="source-guard", fingerprint=f"source-guard-stop:{aid}")
    log.warning("source guard stopped account %s: %s", aid, why)
    return stopped


def _source_guard_fast(aid) -> list[dict]:
    """While a job runs: Google's audit log since the last look, every minute -- a change
    from this tool's addresses or by Google on its behalf stops the account's jobs at
    once. Faster than a recount, but Google's log can lag; the recount every
    SOURCE_GUARD_ACTIVE_SEC is the backstop."""
    import source_guard
    from config import Settings  # noqa: F811
    from db import MigrationDB
    path = _account_db_path(aid)
    if not path or not os.path.isfile(path) or not _account_jobs(aid):
        return []
    d = MigrationDB(path)
    try:
        taken = source_guard.snapshot_taken(d)
        if not taken:
            return []
    finally:
        d.close()
    st = Settings(account_id=aid)
    with open(st.source_sa_key, encoding="utf-8") as fh:
        client_id = json.load(fh).get("client_id")
    now = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    if _source_writer_running(aid):
        _GUARD_AUDIT_SINCE[aid] = now      # the writer's own changes are never read back as Bitport's
        return []
    since = _GUARD_AUDIT_SINCE.get(aid) or time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - 600))
    # Never before the baseline: what happened earlier is in it. The read position left by a seed was replayed when
    # the next job started -- 24 of the seed's own writes stopped a reset of b. (incident #263, 22 Nov 2026).
    since = max(since, source_guard.audit_floor(taken), key=_audit_instant)
    win = source_guard.writer_window(st.source_domain)
    if win and win[1] and _audit_instant(win[1]) > _audit_instant(since):
        since = win[1]          # a seed ran between two looks: its writes are its own, read from after it
    found = source_guard.audit(st, since, client_id)
    _GUARD_AUDIT_SINCE[aid] = now
    hits = [r for r in found.get("byBitport") or [] if r.get("app") != "admin"] + (found.get("byGoogle") or [])
    if hits:
        _stop_account_jobs(aid, f"source guard (audit log): {len(hits)} change(s) on {st.source_domain} by "
                                f"Bitport or by Google on its behalf, e.g. {hits[0].get('event')} {hits[0].get('item')!r}")
    return hits


async def _source_guard_fast_loop() -> None:
    while True:
        try:
            await asyncio.sleep(SOURCE_GUARD_FAST_SEC)
            for acct in accounts_auth.list_accounts():
                aid = acct.get("id") if isinstance(acct, dict) else acct
                try:
                    await _off_loop(_source_guard_fast, aid)
                except Exception as exc:      # noqa: BLE001
                    log.warning("source guard fast watch failed for account %s: %r", aid, exc)
        except asyncio.CancelledError:
            raise
        except Exception:      # noqa: BLE001
            log.exception("source guard fast loop")


async def _source_guard_loop() -> None:
    """Every protected source with a baseline is compared and its audit log read, every
    SOURCE_GUARD_POLL_SEC, until its migration is approved (source_guard.py)."""
    while True:
        try:
            await asyncio.sleep(30)
            for acct in accounts_auth.list_accounts():
                aid = acct.get("id") if isinstance(acct, dict) else acct
                # Every 2 minutes while one of its jobs runs, every 10 otherwise.
                due = SOURCE_GUARD_ACTIVE_SEC if await _off_loop(_account_jobs, aid) else SOURCE_GUARD_POLL_SEC
                if time.monotonic() - _GUARD_LAST.get(aid, 0) < due:
                    continue
                _GUARD_LAST[aid] = time.monotonic()
                try:
                    rep = await _off_loop(_source_guard_one, aid)
                    if rep:
                        log.info("source guard: account %s %s (%s change(s))", aid,
                                 rep.get("verdict"), rep.get("changeCount", 0))
                except Exception as exc:      # noqa: BLE001 - one account must not stop the rest
                    log.warning("source guard failed for account %s: %r", aid, exc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:      # noqa: BLE001
            log.warning("source guard sweep failed: %r", exc)


class SourceGuardAction(WriteAction):
    account_id: int | None = None
    action: Literal["check", "baseline"]


def _source_guard_baseline(aid) -> None:
    """Count the source afresh: the baseline every later check compares with."""
    import source_guard
    from auth import AuthManager
    from config import Settings  # noqa: F811
    from db import MigrationDB
    st = Settings(account_id=aid)
    d = MigrationDB(_account_db_path(aid))
    try:
        source_guard.snapshot(AuthManager(st), st, d)
    finally:
        d.close()


DMS_RETRY_SEC = int(os.getenv("DMS_RETRY_SEC", "3600"))


def _retry_declined_dms() -> list:
    """Ask again, for every account whose DMS was declined (an open dms_not_started incident). The gate was
    decided once, at the end of the split run, and never again: repairs cut account 3's blockers from 188 to
    9 and nothing started it (8 Nov 2026). The same gate decides; only the moment changes."""
    import run_watch
    started = []
    for inc in run_watch.list_incidents("open", limit=None) + run_watch.list_incidents("acknowledged", limit=None):
        if inc.get("kind") != "dms_not_started" or inc.get("account_id") is None:
            continue
        if (inc.get("fingerprint") or "").startswith("dms_stuck:"):
            # Not a declined DMS: one that ran and left emails Google will not import. Retrying it queued a whole
            # import again (a. -> b., 14 Dec 2026, queue #65, ~3 h, behind the Final checks).
            continue
        ok, detail = _start_dms(inc["account_id"], require_clean=True,
                                why="started automatically: the split handoff now passes its gate")
        if ok:
            started.append(inc["account_id"])
        log.info("DMS retry for account %s: %s", inc["account_id"], detail)
    return started


async def _dms_retry_loop() -> None:
    if DMS_RETRY_SEC <= 0:
        return
    while True:
        try:
            await asyncio.sleep(DMS_RETRY_SEC)
            await _off_loop(_retry_declined_dms)
        except asyncio.CancelledError:
            raise
        except Exception as exc:      # noqa: BLE001 - the loop must outlive any one attempt
            log.warning("DMS retry failed: %s", exc)


async def _owed_grants_loop() -> None:
    """Grant an owed share as soon as its colleague has a target account, however the
    account came to exist. Every run's repair already does this, but only after a
    Bitport run: an account an admin added by hand, or one a mirror cycle created, left
    its shares owed until some unrelated run came along."""
    while True:
        try:
            await asyncio.sleep(OWED_POLL_SEC)
            for line in await _off_loop(_grant_owed_everywhere):
                log.info("owed grants: %s", line)
        except asyncio.CancelledError:
            raise
        except Exception as exc:      # noqa: BLE001 - the loop must outlive a bad pass
            log.warning("owed-grant sweep failed: %r", exc)


HOUSEKEEPING_SEC = 900
OVERSIGHT_SEC = int(os.getenv("OVERSIGHT_SEC", "600"))
BACKLOG_USERS = max(1, int(os.getenv("VERIFY_BACKLOG_USERS", "12") or 12))


async def _oversight_loop() -> None:
    """Every 10 minutes: the checks no single run makes (oversight.py) -- repairs that never
    converge, a file far past its budget, a verdict that moved with nothing run, failures nobody has
    named, the source changing under a run, a box too busy to deploy to, a tenant no longer ready,
    an open Google incident, one account's data naming another's domain. Each opens and closes an
    incident like any other. OVERSIGHT_SEC=0 switches it off."""
    import oversight
    if OVERSIGHT_SEC <= 0:
        return
    while True:
        try:
            await asyncio.sleep(OVERSIGHT_SEC)
            r = await _off_loop(oversight.run_once)
            if r["found"] or r["closed"] or r["failed"]:
                log.info("oversight: %d holding, closed %s, failed %s", r["found"], r["closed"], r["failed"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:      # noqa: BLE001 - the loop must outlive any one sweep
            log.warning("oversight sweep failed: %s", exc)
        try:
            await _domain_rename_sweep()
        except asyncio.CancelledError:
            raise
        except Exception as exc:      # noqa: BLE001
            log.warning("domain rename sweep failed: %r", exc)


def _domain_rename_apply_child(aid, **_) -> dict:
    """domain_rename.py apply in its own process: the account's admission row it holds then names
    that process, so a Stop (or the source guard's) interrupts the rewrite -- which rolls back --
    and never this server."""
    import domain_rename
    try:
        p = subprocess.run([PY, "domain_rename.py", "apply", "--account-id", str(aid), "--stop-jobs",
                            "--by", "automatic"], cwd=HERE, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=domain_rename.STOP_WAIT_SEC + 7200)
        return json.loads(p.stdout)
    except (subprocess.TimeoutExpired, ValueError) as exc:
        return {"ok": False, "detail": f"apply did not finish cleanly: {exc}"[:400]}


async def _domain_rename_sweep() -> None:
    """Every configured side is watched for a switch nobody recorded (domain_rename.watch). An account with
    a planned primary-domain rename: once Google shows both sides renamed, stop its jobs, rewrite its ledger
    and config, retake the source baseline. Then every applied switch gets its one final Delta."""
    import domain_rename
    for aid in await _off_loop(domain_rename.watched_accounts):
        try:      # a switch nobody recorded (designzgenius, 17 Dec 2026): watch every configured side
            await _off_loop(domain_rename.watch, aid)
        except Exception as exc:      # noqa: BLE001 - one account's look must not stop the others
            log.warning("domain watch: account %s: %r", aid, exc)
    for aid in await _off_loop(domain_rename.accounts_pending):
        t = _REPAIR_THREADS.get(aid)
        if t is not None and t.is_alive():
            continue            # a repair thread writes the ledger and is on no Stop list; next sweep
        r = await _off_loop(domain_rename.auto_step, aid, baseline=_source_guard_baseline,
                            apply_fn=_domain_rename_apply_child)
        log.info("domain rename: account %s %s", aid, r.get("state"))
    # The last run (operator, 17 Dec 2026): every applied switch, the sweep's or a person's, owes one final
    # Delta of everything since the last run, then nothing more (repairs were paused when it was applied).
    for owed in await _off_loop(domain_rename.final_runs_owed):
        aid = owed["accountId"]
        op = Operator(name="domain switch", role="admin", account_id=aid, login_id=aid, is_superadmin=True)
        try:
            res = await migrate_delta(StartDelta(reason="the final Delta after the domain switch", account_id=aid,
                                                 days=int(owed.get("days") or 7), final=True), op)
            got = json.loads(res.body)
            ok, detail = bool(got.get("ok")), str(got.get("detail"))
        except HTTPException as exc:
            ok, detail = False, f"{exc.status_code}: {exc.detail}"
        except Exception as exc:      # noqa: BLE001
            ok, detail = False, repr(exc)
        await _off_loop(domain_rename.final_run_started, owed, ok, detail)
    # Before a switch: who has which address on the domain in the old Workspace, noted once a day while it is all there.
    import switch_addresses
    for aid in await _off_loop(switch_addresses.due):
        try:
            await _off_loop(switch_addresses.note, aid)
        except Exception as exc:      # noqa: BLE001 - one account must not stop the others
            log.warning("addresses: account %s: %r", aid, exc)
    # Then the cutover checklist (cutover.py), read once that Delta has ended and daily until approval.
    import cutover
    for aid in await _off_loop(cutover.due):
        try:
            await _off_loop(cutover.check, aid)
        except Exception as exc:      # noqa: BLE001 - retried next sweep; one account must not stop the others
            log.warning("cutover check: account %s: %r", aid, exc)


async def _housekeeping_loop() -> None:
    """Every 15 minutes: clear stale scratch files, trim the journal on a full-ish disk, and
    open an incident before the disk is full (housekeeping.py) -- live, a full disk failed
    every write of the dharan -> s. run."""
    import housekeeping
    import run_watch
    from config import Settings  # noqa: F811
    while True:
        try:
            await asyncio.sleep(HOUSEKEEPING_SEC)
            r = await _off_loop(housekeeping.run, Settings().scratch_dir)
            sc = r["scratch"]
            if sc["removed"]:
                log.info("housekeeping: removed %d stale scratch entr(ies), %.1f MB",
                         sc["removed"], sc["bytes"] / 1e6)
            if r["disk"]["pct"] >= housekeeping.WARN_AT_PCT:
                await _off_loop(lambda: run_watch.open_incident(
                    kind="disk_full", title=f"Disk {r['disk']['pct']}% full on this server",
                    summary=(f"{r['disk']['free'] / 1e9:.1f} GB free. A full disk fails every ledger "
                             "write of a running migration. Stale scratch files were already "
                             "cleared; find what else is growing."),
                    account_id=None, job_name="housekeeping", fingerprint="disk_full",
                    severity="error"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:      # noqa: BLE001 - the loop must outlive a bad pass
            log.warning("housekeeping failed: %r", exc)


class StartTeardown(WriteAction):
    """Mirrors StartFullSetup's password handling exactly -- passed to the
    subprocess environment only, excluded from the audit log."""
    project: str = ""
    client_id: str = ""
    admin_email: str = Field(min_length=3)
    admin_password: str = Field(min_length=1, exclude=True)


class TeardownNotice(WriteAction):
    request_id: str = Field(pattern=r"^[a-f0-9]{48}$")
    notice_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    decision: Literal["approve", "decline"]


class TeardownCode(WriteAction):
    # exclude=True: kept out of the audit log like a password -- it signs gcloud in.
    code: str = Field(min_length=4, max_length=512, pattern=r"^[A-Za-z0-9/_.~+=-]+$", exclude=True)


def _teardown_state_path(account_id: int | None) -> str:
    d = os.path.join(HERE, "logs", str(account_id) if account_id is not None else "legacy")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "teardown.json")


# ======================================================================
# Client-side Cloud provisioning handoff.
#
# provision_gcp.py needs an identity with org-level project-creation
# rights -- this process, running on a shared VPS, deliberately never
# holds one (that used to mean Quick Setup's Cloud-provisioning phase
# just failed here with "gcloud is not installed"). Instead, the admin
# runs provision_gcp.py themselves, on their own machine, with their own
# gcloud identity, and the browser -- already holding a real signed-in
# session, unlike a script POSTing with a separately-issued token --
# uploads only the narrow result: a service-account JSON key.
# ======================================================================
class UploadCredentials(WriteAction):
    side: Literal["source", "target"]
    domain: str = Field(min_length=3)
    # exclude=True: same reasoning as StartFullSetup.admin_password above
    # -- _gated() logs body.model_dump() into operator_actions_log
    # unconditionally, and a private key sitting in that viewer-readable
    # table forever is exactly the leak that field already exists to
    # prevent for a password.
    service_account_key: dict = Field(exclude=True)


_SA_KEY_REQUIRED_FIELDS = ("client_email", "client_id", "private_key", "project_id")


import api_routes_cloud  # noqa: E402,F401 -- registers its routes here, in the original order
from api_routes_cloud import (
    gcp_provision,  # noqa: F401
    gcp_status,  # noqa: F401
    apis_enable,  # noqa: F401
    restore_key,  # noqa: F401
    full_setup_redo,  # noqa: F401
    full_setup_start,  # noqa: F401
    full_setup_stop,  # noqa: F401
    full_setup_notice,  # noqa: F401
    full_setup_code,  # noqa: F401
    full_setup_status,  # noqa: F401
    source_guard_view,  # noqa: F401
    source_guard_run,  # noqa: F401
    teardown_known,  # noqa: F401
    teardown_start,  # noqa: F401
    teardown_status,  # noqa: F401
    upload_credentials,  # noqa: F401
)  # noqa: E402


# ======================================================================
# Multi-node claims -- see user_claims.py and migrations/004_user_claims.sql
# ======================================================================
# Worker nodes authenticate with a shared token rather than a session
# cookie: they are unattended machines on the operator's own tailnet, not
# people signing in. The token is the second lock behind the network
# boundary -- Tailscale already limits who can reach this port, and a
# misconfigured node pointed at the wrong coordinator should be refused
# rather than silently claiming another tenant's users.
def node_auth(x_node_token: str = Header(default="")) -> None:
    expected = os.getenv("BITPORT_NODE_TOKEN", "").strip()
    if not expected:
        raise HTTPException(
            503, "this control plane is not accepting worker nodes: set "
                 "BITPORT_NODE_TOKEN to enable multi-node migration")
    if not hmac.compare_digest(x_node_token.strip(), expected):
        raise HTTPException(401, "bad or missing X-Node-Token")


class ClaimBody(BaseModel):
    accountId: int | None = None
    sourceUser: str
    nodeId: str
    services: str = ""
    leaseSeconds: int = user_claims_mod.LEASE_SECONDS
    force: bool = False
    status: str = "DONE"
    detail: str = ""


_PASS_LINE = re.compile(r"^PASS (\d+)/(\d+) pid=(\d+): (\S+)\s*$")


def _run_pass(account_id: int) -> dict | None:
    """Which pass an ORDERED run is on, or None.

    Status is per user, not per service, so once the Drive pass has finished every
    user reads DONE while mail has not started: "300 of 300 users done" for most of
    the run. The run prints a marker as each pass begins; this reads the newest
    one for the live process (matched by pid, since the log outlives runs), so the
    page can say which pass those counts belong to.
    """
    live = [j for j in job_admission.list_active()
            if j.get("account_id") == account_id and j.get("job_name") == "migrate"
            and job_admission.is_live(j) and j.get("pid")]
    if not live:
        return None
    pid = int(live[0]["pid"])
    latest = None
    for line in _job_log_lines(account_id, ("migrate",), 400_000):
        m = _PASS_LINE.match(line)
        if m and int(m.group(3)) == pid:
            latest = {"pass": int(m.group(1)), "of": int(m.group(2)), "services": m.group(4).split(",")}
    return latest


def _migration_progress(account_id: int | None) -> dict:
    """Per-user rollup from ONE account's ledger.

    Counts, never an average. DONE / RUNNING / FAILED / PENDING coexist in
    every real batch, and collapsing them into a single percentage is the
    one thing tui.py's own design notes say never to do -- a run that is 60%
    done and 40% failed is not 60% of a migration.
    """
    empty = {"users": 0, "done": 0, "running": 0, "failed": 0, "pending": 0,
             "itemsSkipped": 0,
             # Mail left for the DMS: owed, so counted apart from a skip (which is a
             # decision). In split mode this is most of the mailbox.
             "itemsDeferred": 0, "awaitingDms": 0,
             # Waiting on something outside the tool (a Workspace licence),
             # not broken. Counted apart so a failure list keeps meaning
             # "investigate this".
             "blocked": 0, "items": 0, "itemsFailed": 0,
             # What stops the DMS: unmapped MAIL failures it would carry across unrewritten. A comment or a
             # Drive file that failed says nothing about mail (8 comment failures held account 3's DMS).
             "mailBlockingDms": 0}
    try:
        from config import DEFERRED_TO_DMS, DELIVERED_BY_DMS, Settings
        path = Settings(account_id=account_id).db_path
    except Exception:      # noqa: BLE001
        return empty
    if not os.path.isfile(path):
        return empty
    try:
        with cpdb.ro(path) as conn:
            out = dict(empty)
            for row in conn.execute(
                    "SELECT status, COUNT(*) n FROM identity_map "
                    "WHERE entity_type='user' GROUP BY status"):
                out["users"] += row["n"]
                if row["status"] == "AWAITING_DMS":
                    out["awaitingDms"] += row["n"]
                key = {"DONE": "done", "RUNNING": "running",
                       "FAILED": "failed",
                       "BLOCKED": "blocked"}.get(row["status"], "pending")
                out[key] += row["n"]
            if out["running"] and not _account_jobs(account_id):
                # A run that died leaves its people RUNNING: the list said "1 user running" beside "idle" (lesson 191).
                out["pending"], out["running"] = out["pending"] + out["running"], 0
            import status_view
            out["wakeAt"] = status_view.paused_until(conn)      # asleep at Google's daily limit is not stopped
            out["items"] = conn.execute(
                "SELECT COUNT(*) n FROM id_mapping").fetchone()["n"]
            out["itemsFailed"] = conn.execute(
                # Prefix, matching itemsSkipped just below and the Failures
                # page: an exact match drops any FAILED_* variant into a gap
                # where it is counted as done, failed and skipped all zero.
                #
                # Scoped to the current corpus (users in identity_map). A
                # reseed leaves audit rows for users that no longer exist --
                # confirmed live: 3 of 4 "failures" belonged to deleted users
                # from a superseded run, so a clean 199-user migration read as
                # "4 failed, 2 retried on the next migration" against people
                # who cannot be retried because they are gone.
                #
                # Not an item a later run mapped: its FAILED row is history, not a gap. Live
                # (account 3, 2026-11-03): 168 of "188 unresolved failures" were 30 October rows for
                # info@'s messages that had since been migrated, and they stopped the DMS starting.
                "SELECT COUNT(*) n FROM audit_log a WHERE a.status LIKE 'FAILED%' "
                "AND EXISTS (SELECT 1 FROM identity_map m "
                "            WHERE m.source_email = a.source_user) "
                "AND NOT EXISTS (SELECT 1 FROM id_mapping mp WHERE mp.source_user = a.source_user "
                "                AND mp.source_id = a.item_id AND mp.type = a.item_type)"
            ).fetchone()["n"]
            from config import DMS_OWED_FAILURES
            out["mailBlockingDms"] = conn.execute(
                "SELECT COUNT(DISTINCT a.source_user || '|' || a.item_id) n FROM audit_log a "
                "WHERE a.status LIKE 'FAILED%' AND a.item_type IN ('message','draft') "
                "AND EXISTS (SELECT 1 FROM identity_map m WHERE m.source_email = a.source_user) "
                "AND NOT EXISTS (SELECT 1 FROM id_mapping mp WHERE mp.source_user = a.source_user "
                "                AND mp.source_id = a.item_id AND mp.type = a.item_type) "
                + "".join(" AND COALESCE(a.error_message,'') NOT LIKE ?" for _ in DMS_OWED_FAILURES),
                tuple(f"%{m}%" for m in DMS_OWED_FAILURES)).fetchone()["n"]
            # Skips were invisible: the page showed migrated and failed with
            # nothing between them, while 56,975 items on a live tenant were
            # neither. A skip is a decision the tool made -- a draft it will
            # not insert, a doc past the export ceiling, a grant it resolved
            # as no longer failing -- and an operator who cannot see them
            # cannot tell a clean run from one that quietly declined half the
            # work.
            # Corpus-scoped like itemsFailed above: audit_counts is a
            # pre-aggregated (item_type,status) table with no user dimension,
            # so it cannot exclude a previous run's deleted users -- it was
            # what folded 1,592 old-run draft-email skips into this run's
            # count. Reading audit_log with the corpus filter costs a scan of
            # SKIPPED rows against the indexed source_user, which a real
            # tenant can afford in exchange for a count that means this run.
            out["itemsSkipped"] = conn.execute(
                "SELECT COUNT(*) n FROM audit_log a WHERE a.status LIKE 'SKIPPED%' "
                "AND a.status <> ? "
                "AND EXISTS (SELECT 1 FROM identity_map m "
                "            WHERE m.source_email = a.source_user)", (DEFERRED_TO_DMS,)
            ).fetchone()["n"]
            out["itemsDeferred"] = conn.execute(
                "SELECT COUNT(*) n FROM audit_log a WHERE a.status = ? "
                "AND EXISTS (SELECT 1 FROM identity_map m "
                "            WHERE m.source_email = a.source_user)", (DEFERRED_TO_DMS,)
            ).fetchone()["n"]
            # Split mail, both halves: what the engine wrote because it carries a Drive link,
            # and what the DMS has delivered since. Only meaningful beside itemsDeferred.
            if out["itemsDeferred"] or conn.execute(
                    "SELECT 1 FROM audit_log WHERE status=? LIMIT 1", (DELIVERED_BY_DMS,)).fetchone():
                for key, status in (("mailWithLinks", "SUCCESS"), ("mailDelivered", DELIVERED_BY_DMS)):
                    out[key] = conn.execute(
                        "SELECT COUNT(*) n FROM audit_log a WHERE a.status = ? AND a.item_type='message' "
                        "AND EXISTS (SELECT 1 FROM identity_map m WHERE m.source_email = a.source_user)",
                        (status,)).fetchone()["n"]
            return out
    except Exception:      # noqa: BLE001 - a ledger mid-migration, or absent
        return empty


UNCOPYABLE = ("SKIPPED_UNEXPORTABLE", "SKIPPED_EXPORT_TOO_LARGE", "SKIPPED_NO_DOWNLOAD", "OVER_DAILY_CAP", "KEPT_NEW_EDIT",
              "COMMENTS_HELD")


def _uncopyable(conn, limit: int = 200) -> tuple[int, list[dict]]:
    """Files Bitport could not move: no Google API could copy them (config.BY_HAND; a
    native over the export ceiling whose files.copy also failed), or nobody may, or one
    is bigger than an account's whole daily allowance and Google refused it, or nobody
    fresh was left today (OVER_DAILY_CAP). They need a person, so they are named, not
    only counted. Corpus-scoped like the skipped panel. The name is the record's first
    line (drive_engine._named); older records have none."""
    marks = ",".join("?" * len(UNCOPYABLE))
    scope = ("AND EXISTS (SELECT 1 FROM identity_map m WHERE m.source_email = a.source_user)")
    n = conn.execute(f"SELECT COUNT(*) c FROM audit_log a WHERE a.status IN ({marks}) "
                     f"AND a.item_type IN ('file','file_edited_twice','comment') {scope}", UNCOPYABLE).fetchone()["c"]
    rows = conn.execute(f"SELECT source_user, item_id, status, error_message FROM audit_log a "
                        f"WHERE a.status IN ({marks}) AND a.item_type IN ('file','file_edited_twice','comment') {scope} "
                        f"ORDER BY source_user, item_id LIMIT ?", (*UNCOPYABLE, limit)).fetchall()
    out = []
    for r in rows:
        name, reason = client_report.name_and_reason(conn, r["item_id"], r["error_message"])
        out.append({"user": r["source_user"], "sourceId": r["item_id"], "name": name,
                    "status": r["status"], "reason": reason[:300]})
    return n, out


# What only a person can move, by Google type, with what to do -- the scan counts them
# before a run (discovery's mime_histogram), so nobody meets them for the first time
# after one.
HAND_TYPES = {**{mime: what[0] for mime, what in BY_HAND.items()}, FORM_MIME: "form"}


def _hand_work(conn) -> dict:
    """From each mapped user's latest source scan: Sites, My Maps and the like (no
    API can copy them), Forms (copied, but their responses Sheet has to be relinked by
    hand) and Docs past the export ceiling (copied server-side; only download/upload
    cannot). Totals plus the users who have any."""
    rows = conn.execute(
        "SELECT d.source_user, d.mime_histogram, d.oversized_native FROM discovery d "
        "JOIN (SELECT source_user, MAX(scanned_at) ts FROM discovery GROUP BY source_user) x "
        "ON d.source_user = x.source_user AND d.scanned_at = x.ts "
        "WHERE EXISTS (SELECT 1 FROM identity_map m WHERE m.source_email = d.source_user)").fetchall()
    totals = {k: 0 for k in (*HAND_TYPES.values(), "oversized")}
    users = []
    for r in rows:
        try:
            hist = json.loads(r["mime_histogram"] or "{}")
        except ValueError:
            hist = {}
        mine = {kind: int(hist.get(mime, 0)) for mime, kind in HAND_TYPES.items()}
        mine["oversized"] = int(r["oversized_native"] or 0)
        for k, v in mine.items():
            totals[k] += v
        if any(mine.values()):
            users.append({"user": r["source_user"], **mine})
    return {"scanned": len(rows), "totals": totals, "users": users[:200]}


def _moves(conn) -> dict | None:
    """What move runs did (TRANSFER_MODE=move): files that left the source for the target
    (one id on both sides), files out of the source and not yet in place -- the next run
    finishes them -- and files move_back.py put back. None when no file ever moved."""
    from config import MOVE_PENDING, MOVED_BACK

    def scoped(alias):
        return (f"AND EXISTS (SELECT 1 FROM identity_map m "
                f"WHERE m.source_email = {alias}.source_user)")
    moved = conn.execute("SELECT COUNT(*) c FROM id_mapping i WHERE type='file' "
                         "AND source_id = target_id " + scoped("i")).fetchone()["c"]
    states = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) n FROM audit_log a WHERE item_type='file' "
        "AND status IN (?, ?) " + scoped("a") + " GROUP BY status", (MOVE_PENDING, MOVED_BACK))}
    if not (moved or states):
        return None
    return {"moved": moved, "waiting": states.get(MOVE_PENDING, 0),
            "movedBack": states.get(MOVED_BACK, 0)}


def _relinks(conn) -> list[dict]:
    """Each copied Form whose source wrote to a responses Sheet: both copies, by name
    and target id, for a person to relink (no API can -- drive_engine._note_form_link)."""
    def target(src: str) -> tuple[str, str]:
        r = conn.execute("SELECT target_id, source_name FROM id_mapping WHERE source_id=? "
                         "LIMIT 1", (src,)).fetchone()
        return (r["target_id"], r["source_name"] or "") if r else ("", "")
    out = []
    for r in conn.execute(
            "SELECT source_user, item_id, error_message FROM audit_log a WHERE item_type='form_link' "
            "AND status='RELINK_BY_HAND' AND EXISTS (SELECT 1 FROM identity_map m "
            "WHERE m.source_email = a.source_user) "
            # Linked since (form_relink.py), or a Google-made "Copy of" Form whose Sheet is
            # Bitport's own target copy: nothing left for a person to do.
            "AND NOT EXISTS (SELECT 1 FROM audit_log b WHERE b.item_type='form_link' "
            "AND b.item_id=a.item_id AND b.status='RELINKED') "
            "AND NOT EXISTS (SELECT 1 FROM id_mapping t WHERE t.target_id=substr(a.error_message, 8)) "
            "ORDER BY source_user LIMIT 200").fetchall():
        sheet_src = (r["error_message"] or "").removeprefix("sheet: ").strip()
        form_tgt, form_name = target(r["item_id"])
        sheet_tgt, sheet_name = target(sheet_src)
        out.append({"user": r["source_user"], "formName": form_name, "formTargetId": form_tgt,
                    "sheetName": sheet_name, "sheetTargetId": sheet_tgt})
    return out


# Ids and URLs differ per item and are exactly what splits one cause into
# thousands of groups. 25+ chars catches Drive/Gmail ids without touching
# ordinary words.
_ID_RE = re.compile(r"[A-Za-z0-9_-]{25,}")
_URL_RE = re.compile(r"https?://\S+")


class _SingleFlightCache:
    """One computation per key, shared by everyone waiting on it.

    The migration detail endpoint aggregates a 2.95M-row audit_log: a
    GROUP BY plus a 200,000-row scan, together about 20 seconds on the VPS.
    The dashboard polls it every 5 seconds. Measured live: 18 requests in
    3 minutes, api_server.py holding 44% CPU on a 2-core box -- more than
    the migration it was reporting on, and taken from it.

    Two separate faults produced that. The endpoint is `async def` doing
    blocking sqlite3 work, so each call pins the event loop rather than
    yielding; and nothing deduplicated concurrent callers, so every poll
    started the whole aggregate again from scratch.

    A plain TTL cache does not fix it on its own -- with the query slower
    than the poll interval, each expiry still admits a stampede. The lock is
    what matters: the first caller computes, everyone else waits for that
    same result. So N pollers, and a second browser tab, cost exactly one
    query.
    """

    def __init__(self, ttl: float):
        self.ttl = ttl
        self._entries: dict = {}
        self._locks: dict = {}
        self._guard = threading.Lock()

    def _purge(self, now: float) -> None:
        """Drop what has expired, rather than keeping it until someone asks
        for that key again.

        An expired entry is already never served -- get() recomputes past
        the deadline either way -- so this frees memory and changes no
        behaviour. It was not free to skip: what these hold is the
        aggregate of a 2.95M-row audit_log, and holding the last one per
        key for the life of the process is how api_server.py reached 905 MB
        RSS on a 3.8 GB box, pushed it into swap, and squeezed the seed run
        it was reporting on. Measured live: idle, the process is flat at
        57 MB for five minutes; the growth all arrives with somebody
        browsing.

        Called under _guard, and the dict holds a handful of keys, so the
        sweep costs nothing worth measuring.
        """
        for k in [k for k, v in self._entries.items() if now >= v[0]]:
            del self._entries[k]

    def get(self, key, produce):
        now = time.monotonic()
        with self._guard:
            self._purge(now)
            hit = self._entries.get(key)
            if hit and now < hit[0]:
                return hit[1]
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:
            # Re-check inside the lock: whoever held it may have just
            # finished, and recomputing here is precisely the stampede.
            now = time.monotonic()
            hit = self._entries.get(key)
            if hit and now < hit[0]:
                return hit[1]
            value = produce()
            self._entries[key] = (time.monotonic() + self.ttl, value)
            return value

    def invalidate(self, key) -> None:
        """After an action that changes what the next read should show."""
        with self._guard:
            self._entries.pop(key, None)


# 15s, not 6. The dashboard polls every 5, so 6 meant roughly every other
# request still paid for the full aggregate. On a migration measured in
# hours, counters 15 seconds stale still read as live, and the expensive
# part of this payload -- failures grouped by cause -- changes far more
# slowly than that.
_DETAIL_CACHE = _SingleFlightCache(ttl=15.0)
# Longer than _DETAIL_CACHE: what it holds is bucketed by day, so it cannot
# meaningfully change inside a minute.
_THROUGHPUT_CACHE = _SingleFlightCache(ttl=60.0)


def _movement(conn, account_id, run_users=(), qs="") -> dict:
    """HOW a migration is moving Drive and mail, not only how fast: the pass it is on,
    each service's method (read from the running process itself, so a launch override
    and the government read-only rule both show), and done against the source's count.
    Counts from the ledger and discovery; nothing estimated."""
    import domain_guard
    import config as cfg
    from config import Settings  # noqa: F811
    st = Settings(account_id=account_id)
    env: dict = {}
    for j in job_admission.list_active():
        if j.get("account_id") == account_id and j.get("job_name") in ("migrate", "delta") and j.get("pid"):
            try:
                with open(f"/proc/{j['pid']}/environ", "rb") as fh:
                    env = dict(x.split("=", 1) for x in fh.read().decode(errors="replace").split("\0") if "=" in x)
            except OSError:
                pass
    mode = env.get("TRANSFER_MODE") or st.transfer_mode
    if domain_guard.is_government(st.source_domain or "") and not (
            mode == "server_side" and cfg.government_exact_copy(account_id)):
        mode = "download_upload"
    split = (env.get("MAIL_ONLY_WITH_LINKS") or "").lower() in ("1", "true", "yes")
    src, tgt = st.source_domain or "the source", st.target_domain or "the target"
    drive_how = {
        "download_upload": f"downloaded from {src} and uploaded to {tgt} through this server "
                           "-- the source is only read",
        "server_side": f"copied by Google straight into {tgt} -- no bytes pass through this server",
        "move": f"moved out of {src} into {tgt} -- one file, not a copy",
    }.get(mode, mode)
    mail_how = (f"emails carrying a Drive link inserted into {tgt} by this tool, links repointed; "
                "the rest by Google's Data Migration Service after the run") if split else (
                f"each email read from {src} and inserted into {tgt} by this tool, "
                "with its labels, read state, date and thread")
    where = (f" AND source_user IN ({qs})" if run_users else "")
    args = tuple(run_users)
    exp = conn.execute(
        "SELECT COALESCE(SUM(d.file_count),0) f, COALESCE(SUM(d.messages_total),0) m FROM discovery d "
        "JOIN (SELECT source_user, MAX(scanned_at) ts FROM discovery"
        + (f" WHERE source_user IN ({qs})" if run_users else "") + " GROUP BY source_user) x "
        "ON d.source_user=x.source_user AND d.scanned_at=x.ts", args).fetchone()
    files = conn.execute("SELECT COUNT(*) FROM id_mapping WHERE type='file'" + where, args).fetchone()[0]
    msgs = conn.execute("SELECT COUNT(*) FROM id_mapping WHERE type='message'" + where, args).fetchone()[0]
    forms = conn.execute("SELECT COUNT(*) FROM audit_log WHERE item_type='file' AND status='SUCCESS' "
                         "AND error_message LIKE 'copied by native_api%'" + where, args).fetchone()[0]
    stage = None
    try:
        lines = _job_log_lines(account_id, ("migrate", "delta"), 2_000_000)
        start = max((i for i, ln in enumerate(lines) if ln.startswith("=== run started")), default=0)
        marks = [ln for ln in lines[start:] if ln.startswith("PASS ")]
        if marks:
            m = re.match(r"PASS (\d+)/(\d+) pid=\d+: (.+)", marks[-1])
            if m:
                stage = {"pass": int(m.group(1)), "of": int(m.group(2)), "services": m.group(3).strip()}
    except Exception:      # noqa: BLE001 - no log: no stage, never a guess
        stage = None
    from migration_progress import drive_baseline_coverage
    return {"stage": stage, "driveBaseline": drive_baseline_coverage(conn, run_users),
            "drive": {"method": mode, "how": drive_how, "filesCopied": files,
                      "filesOnSource": exp["f"] if exp else 0, "formsRebuilt": forms},
            "mail": {"method": "split" if split else "engine", "how": mail_how,
                     "messagesCopied": msgs, "messagesOnSource": exp["m"] if exp else 0}}


def _throughput(conn) -> dict:
    """Items and bytes actually recorded, by day, plus a couple of ratios.

    Deliberately from audit_log rather than run_metrics: run_metrics is
    written by the migrating process and stops the instant a run does, so a
    finished migration reports its last sample indefinitely. These numbers
    are the work itself, so an idle day reads as an idle day.
    """
    by_day = [
        {"day": r["d"], "items": r["n"], "bytes": r["b"]}
        for r in conn.execute(
            "SELECT substr(timestamp,1,10) d, COUNT(*) n, "
            "       COALESCE(SUM(bytes_moved),0) b "
            "  FROM audit_log WHERE status='SUCCESS' "
            " GROUP BY d ORDER BY d DESC LIMIT 14")
    ]
    total_bytes = conn.execute(
        "SELECT COALESCE(SUM(bytes_moved),0) b FROM audit_log").fetchone()["b"]
    files = conn.execute(
        "SELECT COUNT(*) c FROM id_mapping WHERE type='file'").fetchone()["c"]
    grants = conn.execute(
        "SELECT COUNT(*) c FROM audit_log WHERE item_type='acl' "
        "AND status='SUCCESS'").fetchone()["c"]
    busiest = max((d["items"] for d in by_day), default=0)

    # Rate over the last hour of *recorded work*, not the last hour of wall
    # clock: a migration that paused overnight would otherwise report a rate
    # of zero and an infinite ETA, when the right answer is "nothing is
    # running", which the caller can see from `running` anyway.
    recent = conn.execute(
        "SELECT COUNT(*) n, MIN(timestamp) lo, MAX(timestamp) hi FROM ("
        "  SELECT timestamp FROM audit_log WHERE status='SUCCESS' "
        "   ORDER BY id DESC LIMIT 5000)").fetchone()
    per_min = 0.0
    if recent and recent["n"] and recent["lo"] and recent["hi"]:
        try:
            lo = datetime.fromisoformat(recent["lo"].replace("Z", "+00:00"))
            hi = datetime.fromisoformat(recent["hi"].replace("Z", "+00:00"))
            span = (hi - lo).total_seconds()
            if span > 0:
                per_min = round(recent["n"] / (span / 60.0), 1)
        except (ValueError, TypeError):
            per_min = 0.0

    # The denominator ETA needs. discovery is written by `main.py discover`
    # and by inventory.py; with neither ever run there is no expected total,
    # and the only honest ETA is none. A fabricated one is worse than a
    # blank, because it is the number people plan a cutover around.
    exp = conn.execute(
        "SELECT COALESCE(SUM(file_count),0) f, COALESCE(SUM(folder_count),0) d, "
        "       COALESCE(SUM(messages_total),0) m, COALESCE(SUM(total_bytes),0) b FROM ("
        "  SELECT d.* FROM discovery d JOIN ("
        "    SELECT source_user, MAX(scanned_at) ts FROM discovery "
        "     GROUP BY source_user) x"
        "   ON d.source_user=x.source_user AND d.scanned_at=x.ts)").fetchone()
    expected = (exp["f"] + exp["d"] + exp["m"]) if exp else 0
    # The tenant's real, measured size -- discovery's own per-user Drive walk, not an
    # estimate from item counts (files vary from empty to gigabytes each, so an average
    # would be fiction). 0 with the same meaning as expectedItems==0: nobody has run
    # discovery, so there is nothing honest to show, not a fabricated total.
    expected_bytes = exp["b"] if exp else 0
    done = conn.execute(
        "SELECT COUNT(*) c FROM id_mapping "
        " WHERE type IN ('file','folder','message')").fetchone()["c"]
    remaining = max(0, expected - done) if expected else 0
    eta_seconds = None
    eta_reason = ""
    if not expected:
        eta_reason = ("no baseline -- discovery has never run, so there is no "
                      "expected total to subtract from. Run 'Count the source, "
                      "per user'.")
    elif not per_min:
        eta_reason = "nothing has been recorded recently, so there is no rate"
    elif not remaining:
        eta_reason = "everything discovered has migrated"
    else:
        eta_seconds = int(remaining / per_min * 60)

    return {
        # Oldest first, so a chart reads left to right without reversing.
        "byDay": list(reversed(by_day)),
        "bytesMovedTotal": total_bytes,
        "busiestDayItems": busiest,
        # Sharing density. A corpus with grants on a quarter of its files
        # exercises ACL translation heavily; one near zero has barely tested
        # it, which is worth knowing before trusting a clean ACL audit.
        "grantsPerFile": round(grants / files, 3) if files else 0.0,
        "grants": grants,
        "files": files,
        "itemsPerMin": per_min,
        "expectedItems": expected,
        "remainingItems": remaining,
        "expectedBytes": expected_bytes,
        "remainingBytes": max(0, expected_bytes - total_bytes) if expected_bytes else 0,
        "etaSeconds": eta_seconds,
        "etaReason": eta_reason,
    }


def _row_has(row, name: str) -> bool:
    """Does this row carry `name`? sqlite3.Row and dict answer differently."""
    try:
        keys = row.keys()
    except AttributeError:
        return False
    return name in keys


def _run_started_at(account_id: int, active_jobs, oldest_running) -> str:
    """When the current run for this account began.

    This decides which failures are shown as stale, so getting it wrong is
    worse than not having it. The first version inferred it as
    MIN(status_at) over RUNNING and PENDING -- and PENDING includes users the
    run has never touched, carrying timestamps from days earlier, so the
    inferred start landed BEFORE the failures it was meant to age out and
    marked none of them. Live: PENDING oldest 2026-08-20T11:05, the failures
    2026-08-21T17:13.

    active_jobs records the real start, so it wins. Another account's job is
    never borrowed: a run on someone else's tenant says nothing about when
    this one began, and using it would age out this tenant's real failures.
    The RUNNING fallback covers a run started before job registration
    existed; "" means unknown, and the UI must not treat unknown as old.
    """
    for job in active_jobs or []:
        if (job.get("account_id") == account_id
                and job.get("job_name") in _OWNED_JOB_NAMES):
            return job.get("started_at") or ""
    return oldest_running or ""


def _normalise_failure(message: str) -> str:
    """The cause, with the per-item noise removed."""
    msg = _URL_RE.sub("<url>", message or "")
    msg = _ID_RE.sub("<id>", msg)
    return " ".join(msg.split())[:200]


def _group_failures(rows) -> list[dict]:
    """Failures by cause, commonest first, with affected users named.

    Done here rather than in SQL because the normalisation is a regex
    substitution, and grouping on the raw text -- which is what the SQL did
    -- produced one group per FILE instead of one per cause.

    But "not groupable in SQL" was taken to mean "read every row", and those
    are different claims. SQL cannot produce the final grouping; it can
    still collapse identical raw messages first, and a migration's failures
    repeat enormously -- 271,330 rows over 12,198 distinct (type, message)
    pairs on the live ledger. The caller now pre-aggregates, so this
    normalises about 22x fewer strings for exactly the same answer.

    Profiled on the VPS while it was reported as maxing out: with 200,000
    rows arriving here, _normalise_failure ran two regex substitutions on
    each -- 400,000 of them per request -- and was the single largest
    consumer of real CPU in the whole API process.

    `n` is the pre-aggregated row count, defaulting to 1 so the un-aggregated
    form still works and the tests can pass plain rows.
    """
    groups: dict = {}
    seen = list(rows)
    # Asked once, not once per row. Written first as a try/except inside the
    # loop, which profiled at 29.9% of the API's real CPU on its own --
    # exception-handler setup per row is not free, and the answer is a
    # property of the cursor, identical for every row it returns.
    has_n = bool(seen) and _row_has(seen[0], "n")
    # Normalising the same string twice is pure waste: the pre-aggregated
    # rows still repeat messages across users, and the regex is the reason
    # this function is on the profile at all.
    normalised: dict = {}
    for r in seen:
        n = (r["n"] if has_n else 1)
        raw = r["error_message"]
        cause = normalised.get(raw)
        if cause is None:
            cause = normalised[raw] = _normalise_failure(raw)
        key = (r["item_type"], cause)
        g = groups.setdefault(key, {"reason": key[1], "itemType": key[0],
                                    "count": 0, "users": set()})
        g["count"] += n or 1
        if r["source_user"]:
            g["users"].add(r["source_user"])
    out = sorted(groups.values(), key=lambda g: -g["count"])[:25]
    for g in out:
        # A count of affected mailboxes matters as much as the names: "3
        # users" and "all 201" are different problems with the same message.
        g["userCount"] = len(g["users"])
        g["users"] = sorted(g["users"])[:5]
    return out


def _ro_ledger(conn):
    """A MigrationDB over an already-open read-only connection, opening nothing. A bare stub holding only
    `.conn` failed every report section that calls a ledger method (live, dharan's deltas, 29 Nov 2026:
    "'_D' object has no attribute 'one_to_one_summary'", so every report read UNVERIFIED)."""
    from db import MigrationDB
    import types
    d = MigrationDB.__new__(MigrationDB)
    d._local = types.SimpleNamespace(conn=conn)      # what the `conn` property reads
    d.path = conn.execute("PRAGMA database_list").fetchone()[2]   # account isolation reads it
    return d


def _repair_payload(d, account_id: int, since: str | None = None) -> dict:
    """The failure survey, shaped for display.

    One function, two callers: the standalone /api/v2/repair endpoint and the
    migration detail payload. Written twice, the two would drift in exactly
    the way the totals already did.
    """
    import repair
    s = repair.survey(d)
    out = {"accountId": account_id, "total": s["total"], "families": [],
           "unclassified": 0, "error": ""}
    named = 0
    for key, label, fix in (
            ("acl_no_account",
             "share grants refused — the person had no account at the time",
             "resolvable now"),
            ("acl_quota", "share grants refused for rate limits",
             "checked against the target"),
            ("gmail_invalid_label",
             "emails rejected — label pointed at a deleted mailbox",
             "retried on the next migration"),
            ("drive_scope_403",
             "files refused — the token was briefly short a scope",
             "retried on the next migration"),
            ("auth_session_invalid",
             "the impersonation session went invalid mid-run",
             "retried on the next migration"),
            ("user_stale", "users that failed to start and have since migrated",
             "resolvable now"),
            ("false_done", "users marked done that migrated nothing",
             "resolvable now")):
        if s.get(key):
            named += s[key]
            out["families"].append(
                {"key": key, "count": s[key], "label": label, "fix": fix})
    out["unclassified"] = max(0, s["total"] - named)
    # Run failures by kind (known_issues.RUN_KINDS): every cause a run has taught Bitport,
    # open and fixed, with whether it fixes itself. Replaces the remainder above, which read
    # all 194 of dharan -> s.'s failures as "not yet classified".
    try:
        import known_issues
        rk = known_issues.run_failure_summary(d.conn)
        for k in rk["kinds"]:
            if k["id"] == "unclassified":
                continue
            out["families"].append({"key": k["id"], "count": k["open"], "fixed": k["fixed"],
                                    "label": k["title"], "cause": k["cause"], "auto": k["auto"],
                                    "fix": "fixed automatically" if k["auto"] else "needs a person"})
        out["unclassified"] = rk["unclassified"]
    except sqlite3.Error as exc:
        log.warning("run failure kinds unavailable for account %s: %r", account_id, exc)
    # Scoped to this run: stale rows from before a wipe otherwise "activate"
    # as their folders are re-created, and the warning climbs on its own
    # while every folder it names actually holds the grant.
    out["brokenFolders"] = repair.broken_folder_grants(d, since=since)
    # What the last press of the button actually did. Without this the panel
    # shows the same total before and after a repair that is still running,
    # which reads as the button being broken.
    try:
        import db as _dbmod
        out["lastRun"] = _dbmod.last_repair_from(d.conn)
    except (AttributeError, sqlite3.Error) as exc:
        # Narrow on purpose. A bare `except Exception` here hid a live bug
        # for a whole deploy cycle: the panel simply rendered nothing and
        # the payload said null, with no error anywhere to explain it.
        log.warning("last_repair unavailable for account %s: %r",
                    account_id, exc)
        out["lastRun"] = None
    return out


def _running_users(conn, limit: int = 40) -> list[dict]:
    """Who is in flight right now, and what each has actually moved.

    The headline counters go still for hours on a real run: a user flips to
    DONE only when every one of its services finishes, so 24 large mailboxes
    all mid-flight means done/running/pending do not change at all while
    hundreds of thousands of items move. Watching that, the only honest
    conclusion is that the tool is stuck.

    One grouped scan rather than three correlated subqueries per user --
    0.47s against a live 800k-row ledger instead of 1.23s, and the payload
    is rebuilt on every poll. item_type comes from the row carrying
    MAX(timestamp): SQLite defines a bare column alongside min/max as
    coming from that row, which is what makes "what is it on now" free
    rather than a second query per user.
    """
    rows = conn.execute(
        "SELECT a.source_user, COUNT(*) AS items, "
        "       MAX(a.timestamp) AS last_at, a.item_type AS last_type, "
        "       i.status_at AS started_at "
        "  FROM audit_log a "
        "  JOIN identity_map i ON i.source_email = a.source_user "
        " WHERE i.status = 'RUNNING' AND a.timestamp >= i.status_at "
        " GROUP BY a.source_user "
        " ORDER BY items DESC LIMIT ?", (limit,)).fetchall()
    return [{"sourceUser": r["source_user"], "items": r["items"],
             "lastType": r["last_type"], "lastAt": r["last_at"],
             "startedAt": r["started_at"]} for r in rows]


def _progress_since(conn, started_at: str | None) -> dict | None:
    """Rows this run has touched, by outcome.

    audit_log upserts on (user, item, type), so a row's timestamp is its
    LAST attempt -- which is exactly what "touched by this run" means.

    The bound is truncated to whole seconds first. active_jobs stamps
    milliseconds (2026-08-26T02:36:57.722Z) and audit_log does not
    (02:43:27Z); '.' sorts below 'Z', so comparing the two forms directly
    pulls in rows from up to a second before the run began. Both are ISO
    with the same T and Z, which is what makes a string comparison safe at
    all -- SQLite's own datetime() returns a SPACE separator, and 'T' > ' ',
    so a window built from it matches every row of the day.
    """
    if not started_at:
        return None
    bound = started_at
    if "." in bound:
        bound = bound.split(".", 1)[0] + "Z"
    row = conn.execute(
        "SELECT "
        " SUM(CASE WHEN status='SUCCESS' THEN 1 ELSE 0 END) moved,"
        " SUM(CASE WHEN status LIKE 'FAILED%' THEN 1 ELSE 0 END) failed,"
        " SUM(CASE WHEN status LIKE 'SKIPPED%' THEN 1 ELSE 0 END) skipped "
        "FROM audit_log WHERE timestamp >= ?", (bound,)).fetchone()
    return {"moved": row["moved"] or 0, "failed": row["failed"] or 0,
            "skipped": row["skipped"] or 0, "since": bound}

def _this_run(samples: list[dict]) -> list[dict]:
    """The newest run's samples only (newest first). run_metrics keeps the last
    240 rows whoever wrote them, so the charts joined a run from two days ago to
    this one -- and read the fresh limiter's 40/s after a 281/s sample as a
    pushback. A sample without a readable time or elapsed_sec keeps everything."""
    def at(s):
        try:
            return _dt.datetime.fromisoformat(
                str(s.get("recordedAt")).replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    t0, elapsed = at(samples[0]), samples[0].get("elapsed_sec")
    if t0 is None or not isinstance(elapsed, (int, float)):
        return samples
    start = t0 - elapsed - 60           # a minute's slack for the first flush
    return [s for s in samples if (at(s) or 0) >= start]


def _apis_for_the_run(account_id: int | None) -> list[str]:
    """Every required Cloud API on, before a run that needs it: enabled on the TARGET
    project, only reported on the SOURCE one. Live, Docs/Sheets/Slides were off on
    both, so every in-place link rewrite 403'd and nothing had said so.

    The source is reported, not changed: its service account can live in the
    client's own Cloud project, and switching an API on there is a change on the
    client's side -- the one thing a migration must not make. Never blocks a launch.
    """
    try:
        import ensure_apis
        from config import Settings
        st = Settings(account_id=account_id)
        notes = []
        tgt = ensure_apis.ensure(st, "target", do_enable=True)
        on = [a for a, err in (tgt.get("enabled_now") or {}).items() if not err]
        bad = [a for a, err in (tgt.get("enabled_now") or {}).items() if err]
        if on:
            notes.append(f"enabled on the target project: {', '.join(on)}")
        if bad:
            notes.append(f"could not enable on the target project: {', '.join(bad)}")
        # Adminless: no key there to ask with, and readiness asks the sign-in app's project as the people who signed in.
        src = {} if st.source_auth == "user" else ensure_apis.ensure(st, "source", do_enable=False)
        off = [a for a in ensure_apis.REQUIRED_APIS if a in (src.get("disabled") or [])]
        if off:
            notes.append(f"off on the source project (not changed -- press Enable missing "
                         f"APIs if that project is ours): {', '.join(off)}")
        return notes
    except Exception as exc:      # noqa: BLE001 - never blocks the launch
        return [f"Cloud APIs not checked ({str(exc)[:80]})"]


def _limiter_history(samples: list[dict]) -> dict:
    """{limiter: [{t, rate, kind}]}, oldest first -- the rate limiters'
    sawtooth over the window the snapshots cover.

    Two sources, merged. Each snapshot holds every limiter's rate AT THAT
    MOMENT (kind "sample") -- coarse, but present in history recorded before
    events existed. Runs since also record each probe and backoff as it
    happens, which is what shows the actual shape: a climb by probes, then a
    sharp drop at each quota pushback. `samples` is newest first.
    """
    by: dict[str, list[dict]] = {}
    for s in reversed(samples):
        try:
            when = _dt.datetime.fromisoformat(
                str(s.get("recordedAt")).replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=_dt.timezone.utc)
            t = when.timestamp()
        except ValueError:
            t = None
        for name, st in (s.get("limiters") or {}).items():
            if t is not None and isinstance(st, dict) and "rate" in st:
                by.setdefault(name, []).append(
                    {"t": t, "rate": st["rate"], "kind": "sample"})
        for name, events in (s.get("limiter_events") or {}).items():
            for e in events:
                if isinstance(e, (list, tuple)) and len(e) == 3:
                    by.setdefault(name, []).append(
                        {"t": e[0], "rate": e[1], "kind": e[2]})
    for points in by.values():
        points.sort(key=lambda p: p["t"])
    return by


import api_routes_claims  # noqa: E402,F401 -- registers its routes here, in the original order
from api_routes_claims import (
    claims_acquire,  # noqa: F401
    claims_renew,  # noqa: F401
    claims_finish,  # noqa: F401
    claims_release,  # noqa: F401
    sharing,  # noqa: F401
    migration_map_view,  # noqa: F401
    mail_links,  # noqa: F401
    owed_grants,  # noqa: F401
    list_migrations,  # noqa: F401
    test_report_latest,  # noqa: F401
    test_report_run,  # noqa: F401
    repair_survey,  # noqa: F401
    repair_apply,  # noqa: F401
)  # noqa: E402
import api_routes_consent  # noqa: E402,F401 -- the consent checklist and its supervisor approval (17 Dec 2026)
from api_routes_consent import consent_state, consent_send, consent_requests, consent_decide  # noqa: E402,F401


# ---------------------------------------------------------------------------
# Run reports: one saved, judged document per run (run_report.py), reachable
# whether or not anything is running -- the point of the Final Report tab is
# that the answer to "how did it go" is still there tomorrow.
# ---------------------------------------------------------------------------
class StartTally(WriteAction):
    """Count both tenants and spot-check a sample. Read-only on the tenants;
    the result lands in the ledger, where the next report reads it."""
    account_id: int | None = None
    users: list[str] = Field(default_factory=list)   # empty = every mapped user
    sample_users: int = Field(default=5, ge=0, le=50)
    counts_only: bool = False


class GenerateReportRequest(BaseModel):
    kind: str = "migration"
    account_id: int | None = None


WATCH_POLL_SEC = int(os.getenv("RUN_WATCH_POLL_SEC", "30"))


def _job_log_lines(account_id, names, max_bytes: int = 4_000_000) -> list[str]:
    """The newest of these jobs' logs, up to its last `max_bytes`. Read from the
    end: the files are appended to across every run and can be large."""
    from webui import job_log_path
    best, best_m = None, -1.0
    for n in names:
        try:
            p = job_log_path(account_id, n)
            m = os.path.getmtime(p)
        except OSError:
            continue
        if m > best_m:
            best, best_m = p, m
    if not best:
        return []
    with open(best, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        fh.seek(max(0, fh.tell() - max_bytes))
        return fh.read().decode("utf-8", "replace").splitlines()


def _watch_transcript(account_id, job_name) -> list[str]:
    try:
        return _job_log_lines(account_id, (job_name,), 65536)[-200:]
    except Exception:      # noqa: BLE001 - a missing log is not a reason to lose an incident
        return []


def _watch_rc_for(account_id, job_name, started_epoch) -> int | None:
    """The exit code of a run this process did not launch, if the launcher left
    one. webui's Job archives each run's result with its rc; use it only when
    it is THIS run's (started when the watcher saw it start) -- the previous run
    of the same job leaves a result too, and its code would be a lie."""
    try:
        from webui import load_job_result
        res = load_job_result(account_id, job_name)
        if (res and res.get("rc") is not None and started_epoch is not None
                and res.get("started") is not None
                and abs(float(res["started"]) - started_epoch) <= 180):
            return int(res["rc"])
    except Exception:      # noqa: BLE001
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
    return None


def _watch_log_path(account_id, job_name):
    from webui import job_log_path
    return job_log_path(account_id, job_name)


def _watch_make_report(account_id, job_name, kind, run) -> dict | None:
    """Build and save the report for a run that just ended. Returns the saved
    report, or None where there is nothing to report on."""
    import run_report
    st = _report_settings(account_id)
    if kind == "seed":
        meta = run_report.generate(None, st, account_id, kind="seed", run=run,
                                   transcript=_job_log_lines(account_id, (job_name,)))
    else:
        path = st.db_path
        if not path or not os.path.isfile(path):
            return None
        with cpdb.ro(path) as conn:
            d = _ro_ledger(conn)
            meta = run_report.generate(d, st, account_id, kind="migration", run={**(run or {}), "job": job_name},
                                       transcript=_watch_transcript(account_id, job_name))
    return run_report.load_report(account_id, meta["id"])


async def _watch_runs() -> None:
    """Observe runs for as long as the server is up. See run_watch."""
    import run_watch
    watcher = run_watch.Watcher(
        list_active=job_admission.list_active, is_live=job_admission.is_live,
        make_report=_watch_make_report, ledger_path_for=_account_db_path, rc_for=_watch_rc_for,
        transcript_for=_watch_transcript, log_path_for=_watch_log_path)
    while True:
        try:
            await asyncio.sleep(WATCH_POLL_SEC)
            await _off_loop(watcher.tick)
            await _off_loop(error_resolution_api.dispatch_rechecks, sys.modules[__name__])
        except asyncio.CancelledError:
            raise
        except Exception as exc:      # noqa: BLE001 - the watcher must outlive any single bad look
            log.warning("run watcher pass failed: %r", exc)


def _reports_account(op: Operator, account_id: int | None) -> int | None:
    """The account a report request is about, and a refusal if the caller may
    not see it. Login itself is enforced in each route, where the
    endpoint-auth audit can see it."""
    aid = account_id or _account_in_context(op)
    if aid:
        _require_account_access(aid, op)
    return aid


def _report_settings(account_id: int):
    """The account's tenant settings, for a report. Its own seam so a test can
    stand in a ledger without redirecting every other use of Settings (the
    session lookup included)."""
    from config import Settings  # noqa: F811
    return Settings(account_id=account_id)


def _job_log_tail(account_id: int, names=("migrate", "delta")) -> list[str]:
    """The end of the newest migration log for an account."""
    return _job_log_lines(account_id, names, 65536)[-200:]


def _report_or_404(op: Operator, account_id: int | None, run_id: str):
    aid = _reports_account(op, account_id)
    import run_report
    try:
        return aid, run_report, run_report.report_file(aid, run_id, "json")
    except ValueError:
        raise HTTPException(404, "no such report")


import api_routes_reports  # noqa: E402,F401 -- registers its routes here, in the original order
from api_routes_reports import (
    run_reports,  # noqa: F401
    generate_run_report,  # noqa: F401
    start_tally,  # noqa: F401
    run_report_json,  # noqa: F401
    run_report_pdf,  # noqa: F401
)  # noqa: E402


# ---------------------------------------------------------------------------
# Incidents: problems the watcher found, with the hand-off for fixing them.
# ---------------------------------------------------------------------------
class IncidentStatusRequest(BaseModel):
    status: str
    note: str = ""


def _incident_for(op: Operator, incident_id: int) -> dict:
    import run_watch
    inc = run_watch.get_incident(incident_id)
    login = getattr(op, "login_id", None)
    login = login if login is not None else op.account_id
    if not inc or not accounts_auth.may_open(login, op.is_superadmin, inc["account_id"]):
        raise HTTPException(404, "no such incident")
    return inc


class JoinCodeRequest(BaseModel):
    account_id: int | None = None


def _inventory_scan_path(side: str, account_id: int | None) -> str:
    d = os.path.join(HERE, "logs") if account_id is None \
        else os.path.join(HERE, "logs", str(account_id))
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"inventory-scan-{side}.json")


# One deep scan at a time per (account, side). Each one walks every file
# every sampled user owns; two of them racing would double the API load for
# no extra information.
_SCANS: dict[tuple, threading.Thread] = {}
_SCANS_LOCK = threading.Lock()

# How long without a heartbeat before a "running" scan is treated as dead.
# One account's Drive walk can take ~3 minutes on a real tenant and the
# heartbeat only ticks as accounts complete, so this has to clear that by a
# margin -- calling a slow scan dead is as wrong as believing a dead one.
SCAN_STALE_AFTER_S = 900


def _mark_stale_scan(data: dict) -> dict:
    """A scan claiming to run whose heartbeat has stopped is not running.

    The thread lives in the API process, so a restart -- every deploy --
    takes it with no chance to record that. Confirmed live: a scan started
    at 06:30:52, a deploy restarted the server at 06:31:01, and the file
    still said running a quarter of an hour later. The panel faithfully
    rendered "reading the tenant..." forever and could not recover without
    the file being deleted by hand. Believing the file over the clock is
    what made it unrecoverable.
    """
    if not data.get("running"):
        return data
    beat = data.get("heartbeat") or data.get("startedAt") or 0
    if time.time() - beat > SCAN_STALE_AFTER_S:
        data["running"] = False
        data["interrupted"] = True
        data["error"] = (
            "the scan stopped without finishing — most likely the server "
            "restarted under it (a deploy does that). Nothing was changed; "
            "start it again.")
    return data


@app.post("/api/v2/setup/tenant-inventory/scan")
async def start_tenant_inventory_scan(side: str, limit: int = 250,
                                      accounts: int = 0,
                                      op: Operator = Depends(operator)):
    """Start a deep scan in the background, and return immediately.

    Why this is not just the GET with deep=true
    -------------------------------------------
    That is what it was, and it 502'd. Walking one real account's Drive to
    read ACLs took 180 seconds; the proxy logged `EOF` after 91s and the
    browser got a 502 with nothing to show for the three minutes of API
    calls already spent. No timeout tuning fixes that -- a scan whose honest
    duration is minutes to hours cannot live inside a request, and making
    the request survive longer only moves the failure to the next hop.

    So it writes its result to disk (the same shape full-setup already uses)
    and the panel polls. That also removes the reason the synchronous
    version had to sample only five accounts: a background job can walk the
    whole tenant, and `accounts=0` means exactly that.
    """
    if side not in ("source", "target"):
        raise HTTPException(400, "side must be source or target")
    require_login(op)

    key = (op.account_id, side)
    out = _inventory_scan_path(side, op.account_id)

    with _SCANS_LOCK:
        running = _SCANS.get(key)
        if running is not None and running.is_alive():
            return {"started": False, "detail": "a scan is already running"}

        def _run() -> None:
            import tenant_inventory
            from config import Settings

            started = time.time()

            def _write(payload: dict) -> None:
                try:
                    tmp = out + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as fh:
                        json.dump(payload, fh)
                    os.replace(tmp, out)
                except OSError:
                    pass

            # heartbeat, not just `running`. A thread in this process dies
            # with the process, and a deploy restarts it -- observed: a scan
            # was killed nine seconds in and its file claimed "running" for
            # the next fifteen minutes, so the panel polled a corpse. The
            # reader treats a stale heartbeat as interrupted.
            _write({"running": True, "startedAt": started,
                    "heartbeat": time.time(), "done": 0, "scanTotal": 0})

            def _progress(done: int, total: int) -> None:
                _write({"running": True, "startedAt": started,
                        "heartbeat": time.time(), "done": done,
                        "scanTotal": total})

            try:
                # accounts=0 -> every account. The sample cap exists for the
                # synchronous path's benefit, and this path has no such
                # constraint.
                snap = tenant_inventory.snapshot(
                    Settings(account_id=op.account_id), side, limit=limit,
                    deep=True,
                    deep_sample=accounts or 10 ** 9,
                    on_progress=_progress)
                snap["running"] = False
                snap["elapsed"] = round(time.time() - started, 1)
            except Exception as exc:      # noqa: BLE001 - report, never 500
                snap = {"running": False, "error": str(exc)[:300],
                        "elapsed": round(time.time() - started, 1)}
            # WHEN, not just how long it took. Without this a finished scan
            # has no age at all, and the panel renders an 18-minute walk of
            # the tenant as current fact forever. Live, it reported 223,624
            # emails and 515,292 files for a tenant a reset had just emptied
            # -- the same shape of wrong as a Final Report calling a running
            # migration complete.
            snap["finishedAt"] = time.time()
            _write(snap)

        t = threading.Thread(target=_run, name=f"inv-scan-{side}", daemon=True)
        _SCANS[key] = t
        t.start()
    return {"started": True, "detail": "scan running"}


def _scan_domain_matches(data: dict, side: str,
                         account_id: int | None) -> tuple[bool, str]:
    """Whether a cached scan belongs to the side's CURRENTLY configured
    tenant, and what that current domain is.

    A scan is keyed by (account, side), not by domain, so setting a new
    source up over an old one leaves the previous tenant's deep walk on disk
    under the same key. Returning it labels one tenant's 200 accounts and
    14 GB as the current tenant's -- the "why is it showing the old tenant"
    bug. Case-insensitive: a domain is, and dropping a scan over New.Example
    vs new.example would re-walk 200 accounts for nothing.
    """
    try:
        from config import Settings
        s = Settings(account_id=account_id)
        current = (s.source_domain if side == "source" else s.target_domain) or ""
    except Exception:      # noqa: BLE001 - a config read must not 500 a GET
        current = ""
    scanned = (data.get("domain") or "").strip().lower()
    if current and scanned and scanned != current.strip().lower():
        return False, current
    return True, current


class ReuseKey(WriteAction):
    side: Literal["source", "target"]
    from_account_id: int
    account_id: int | None = None
    # Which side's key to take from the other account (default: the same side). A source
    # key can be given as a target: delegation follows the client id.
    from_side: Literal["source", "target"] | None = None


def _license_headroom_warning(account_id: int) -> str:
    """Empty, or a warning appended to a just-linked pair's own success
    message.

    Live: a migration auto-provisioned 299 missing target accounts, hit
    "Domain user limit reached. Start paid subscription." 99 users in, and
    nobody found out until three hours into a run that had already started
    writing data -- a wall of invalid_grant failures that read as a broken
    migration when it was really a target tenant with too few licences for
    the source it was about to receive.

    Google exposes assigned-seat counts (Licensing API) but not remaining
    capacity without a Reseller scope this tool does not request, so the
    real ceiling still cannot be known ahead of time -- what can be checked
    for free, with the Directory access every setup already grants, is
    whether the target's CURRENT user count already looks too small to
    hold the source's. Not a proof either way: a target can rightfully
    have fewer users today and still have room to grow. But it is the one
    signal available before the first account gets created, so it is
    surfaced the moment both tenants are actually linked -- the earliest
    point a comparison is even possible -- rather than only discovered by
    hitting the wall itself.
    """
    try:
        from config import Settings
        from auth import AuthManager
        import tenant_inventory

        settings = Settings(account_id=account_id)
        auth = AuthManager(settings)
        src_n = len(tenant_inventory.list_accounts(
            auth, "source", settings.source_domain))
        tgt_n = len(tenant_inventory.list_accounts(
            auth, "target", settings.target_domain))
    except Exception:      # noqa: BLE001 - advisory only, never blocks linking
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return ""
    if tgt_n < src_n:
        return (f"  ⚠ {settings.source_domain} has {src_n} user(s); "
                f"{settings.target_domain} currently has only {tgt_n}. "
                "If the target's Workspace plan does not have at least "
                f"{src_n} licensed seats, provisioning will fail partway "
                "through migration with \"Domain user limit reached\" -- "
                "check its subscription before migrating.")
    return ""


class LinkDomains(WriteAction):
    source_account_id: int
    source_side: str
    target_account_id: int
    target_side: str
    # Set to re-link a domain that was evicted from its slot rather than the
    # one that currently holds it. 009_superseded_configs.sql kept the old
    # domain, admin and a backup of its key precisely so it "can be seen (and
    # later re-linked)" -- this is that re-link.
    source_superseded_id: int | None = None
    target_superseded_id: int | None = None


class DomainGuardRevoke(WriteAction):
    domain: str
    # The same "type it back" gate every other action that can empty or
    # write fabricated data into a tenant already uses (see StartMigration's
    # confirm_domain). Turning OFF the one thing standing between a typo
    # and a client's tenant deserves the identical friction as the actions
    # it unblocks -- a reason field alone is a text box, not a gate.
    confirm_domain: str = Field(description="must match domain")


class DomainGuardRestore(WriteAction):
    domain: str


class ConnectRequest(BaseModel):
    """Either a code plus where to redeem it, or the whole command line."""
    coordinator: str = ""
    code: str = ""
    command: str = ""


def _start_node_agent() -> dict:
    """Run node_agent.py here, and keep it running across restarts if we can.

    Two separate things, and the order matters: start it now so the machine
    is useful immediately, then try to make that survive a reboot. A failure
    to do the second is not a failure of the first.

    start_new_session so it outlives the request that launched it -- without
    it the agent dies with this worker, and the node goes quiet again for
    reasons nobody would connect to a page they clicked minutes earlier.
    """
    import shutil  # noqa: F811
    import subprocess

    script = os.path.join(HERE, "node_agent.py")
    if not os.path.isfile(script):
        return {"started": False, "detail": "node_agent.py is not in this install"}

    python = os.path.join(HERE, ".venv", "bin", "python")
    if not os.path.isfile(python):
        python = sys.executable

    # Already running? Starting a second one would double every poll and
    # race the first to launch the same migration.
    try:
        existing = subprocess.run(["pgrep", "-f", "node_agent.py"],
                                  capture_output=True, text=True, timeout=10)
        if existing.returncode == 0 and existing.stdout.strip():
            return {"started": True, "detail": "already running"}
    except Exception:      # noqa: BLE001 - no pgrep is not a reason to stop
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)

    detail = "started"
    try:
        log = open(os.path.join(HERE, "logs", "node_agent.log"), "a",
                   encoding="utf-8")
    except OSError:
        log = subprocess.DEVNULL
    try:
        kwargs = {"start_new_session": True} if hasattr(os, "setsid") else {}
        subprocess.Popen([python, script], cwd=HERE, stdout=log,
                         stderr=subprocess.STDOUT, **kwargs)
    except Exception as exc:      # noqa: BLE001
        return {"started": False, "detail": str(exc)[:160]}

    # And across reboots. Best effort: a box without systemd still has a
    # running agent from the line above.
    if shutil.which("systemctl"):
        try:
            unit = os.path.expanduser("~/.config/systemd/user/bitport-node.service")
            os.makedirs(os.path.dirname(unit), exist_ok=True)
            with open(unit, "w", encoding="utf-8") as fh:
                fh.write("[Unit]\nDescription=Bitport worker node agent\n"
                         "After=network-online.target\n\n[Service]\n"
                         f"WorkingDirectory={HERE}\n"
                         f"ExecStart={python} {script}\n"
                         "Restart=always\nRestartSec=10\n\n"
                         "[Install]\nWantedBy=default.target\n")
            subprocess.run(["systemctl", "--user", "daemon-reload"],
                           capture_output=True, timeout=20)
            r = subprocess.run(["systemctl", "--user", "enable",
                                "bitport-node.service"],
                               capture_output=True, timeout=20)
            if r.returncode == 0:
                detail = "started, and enabled at boot"
        except Exception:      # noqa: BLE001 - the running agent is the point
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
    return {"started": True, "detail": detail}


class DirectiveRequest(BaseModel):
    account_id: int | None = None
    run: bool = False
    services: str = ""
    # 'migrate' (default, unchanged) or 'seed'. A node polls ONE directive
    # per account -- this says which kind of work it names, not a second
    # independent switch.
    kind: str = "migrate"
    # webui.seed_argv()'s own request body (confirm_domain, scale, users,
    # ...), required when kind == 'seed'. Validated the same way a local
    # seed is, before anything is written -- see set_node_directive.
    seed: dict | None = None


class NodeWorkFlag(BaseModel):
    node_id: str
    takes_work: bool


class WipeNowRequest(BaseModel):
    confirm: str = ""
    reason: str = ""


# The account the dead man check-in is enrolled under. Not a Google
# address on purpose: this seed exists to prove a person is alive, and
# pinning it to a tenant account would tie the switch's fate to whether
# that tenant still exists.
CHECKIN_ACCOUNT = "deadman@bitport"


def _checkin_enrolled() -> bool:
    """Whether the check-in account already holds an authenticator seed."""
    try:
        import totp
        return bool(totp.load_secrets().get(CHECKIN_ACCOUNT))
    except Exception:      # noqa: BLE001 - an unreadable store is not proof
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return False       # of enrolment, and must not seal the page shut


def _refuse_new_authenticator(email: str = CHECKIN_ACCOUNT) -> None:
    """Sealed once a seed exists: no second phone, no replacement.

    The check-in account's codes are the ONLY thing holding this machine
    open (deadman.py's require_checkin mode ignores every incidental
    signal), so every authenticator holding that seed is another party who
    can keep the switch from firing -- and handing the seed out again is how
    that happens, whether by re-enrolling, re-scanning the QR, or writing a
    new secret over it.

    Deliberately not a config flag anyone could clear from the same web
    session they would use to enrol. The existence of the seed IS the seal.
    Recovery is by root on the box (/etc/bitport/totp.env), which is the
    right level for it: the switch exists to defend against losing the
    machine, not against its owner standing in front of it.
    """
    who = (email or "").strip().lower() or CHECKIN_ACCOUNT
    if who != CHECKIN_ACCOUNT:
        return
    if _checkin_enrolled():
        raise HTTPException(409, (
            "the check-in authenticator is already enrolled and no further "
            "admissions are accepted. Its codes are the only thing holding "
            "this machine open, so the seed is never handed out twice. To "
            "re-enrol, clear the entry in /etc/bitport/totp.env as root on "
            "the box."))


class TotpSecret(BaseModel):
    email: str
    secret: str


class CheckinRequest(BaseModel):
    code: str
    email: str = ""


import error_resolution_api
error_resolution_api.register(app, sys.modules[__name__])


import api_routes_incidents  # noqa: E402,F401 -- registers its routes here, in the original order
from api_routes_incidents import (
    run_incidents,  # noqa: F401
    run_incident_brief,  # noqa: F401
    set_run_incident_status,  # noqa: F401
    metrics_for_me,  # noqa: F401
    metrics_runs,  # noqa: F401
    migration_metrics,  # noqa: F401
    migration_detail,  # noqa: F401
    node_join_details,  # noqa: F401
    create_join_code,  # noqa: F401
    redeem_join_code,  # noqa: F401
    claims_list,  # noqa: F401
    get_tenant_inventory_scan,  # noqa: F401
    get_scope_options,  # noqa: F401
    get_tenant_inventory,  # noqa: F401
    setup_readiness,  # noqa: F401
    setup_capacity,  # noqa: F401
    reuse_key,  # noqa: F401
    get_tenant_config_status,  # noqa: F401
    verified_domains,  # noqa: F401
    all_configured_domains,  # noqa: F401
    domain_guard_status,  # noqa: F401
    domain_guard_revoke,  # noqa: F401
    domain_guard_restore,  # noqa: F401
    link_domains,  # noqa: F401
    connect_to_coordinator,  # noqa: F401
    join_code_status,  # noqa: F401
    get_node_directive,  # noqa: F401
    set_node_directive,  # noqa: F401
    set_node_takes_work,  # noqa: F401
    forget_node,  # noqa: F401
    deadman_status,  # noqa: F401
    mfa_code,  # noqa: F401
    mfa_qr,  # noqa: F401
    mfa_store_secret,  # noqa: F401
    deadman_touch,  # noqa: F401
    deadman_enrol,  # noqa: F401
    deadman_checkin,  # noqa: F401
    deadman_wipe_now,  # noqa: F401
    heartbeat,  # noqa: F401
)  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    import uvicorn

    # Every write this server launches (migrate, benchmark, provision,
    # coverage) is a subprocess started with `dict(os.environ)` -- this
    # process's own environment. Started with a bare `python api_server.py`
    # (or a systemd unit, or start_control_plane.sh before it grew the same
    # fix) that never sourced env.sh, none of them would have
    # SOURCE_DOMAIN/SOURCE_ADMIN/the SA key paths, and every subprocess
    # would fail on missing config -- silently, since Settings() defaults
    # most of it to empty strings rather than raising. webui.py has always
    # loaded env.sh this way in its own main(); this brings api_server.py
    # to parity rather than relying on whatever launched it to have done so.
    try:
        from wizard import load_env

        loaded = load_env(os.path.join(HERE, "env.sh"))
        for key, value in loaded.items():
            os.environ.setdefault(key, value)
        if loaded:
            print(f"loaded {len(loaded)} setting(s) from env.sh")
    except Exception as exc:  # noqa: BLE001 - the API should still start
        print(f"could not read env.sh: {exc}", file=sys.stderr)

    ap = argparse.ArgumentParser(description="Migration Command Center API")
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args(argv)
    if args.host not in ("127.0.0.1", "localhost"):
        print("WARNING: this process can start migrations and revoke ACLs on "
              "both tenants. Binding it off loopback exposes that to anyone "
              "who finds the port. Use an SSH tunnel instead.", file=sys.stderr)
    # Open browser tabs hold a /ws handler each; without a bound uvicorn waited on them until systemd killed it after
    # 90 s, on every restart and deploy (l3novo, 7 Dec 2026). Runs are their own processes and are not affected.
    uvicorn.run(app, host=args.host, port=args.port, log_level="info",
                timeout_graceful_shutdown=int(os.getenv("API_GRACEFUL_SHUTDOWN_SEC", "5")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
