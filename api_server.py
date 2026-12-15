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
import shutil
from concurrent.futures import ThreadPoolExecutor
import hmac
from contextlib import asynccontextmanager
import json
from datetime import datetime
import datetime as _dt
import logging
import os
import re
import socket
import sqlite3
import subprocess
import threading
import sys
import time
from typing import Any, Callable, Literal

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    from fastapi import (Cookie, Depends, FastAPI, Header, HTTPException, Query,
                         Request, Response, WebSocket, WebSocketDisconnect)
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
    from pydantic import BaseModel, Field
except ImportError:  # pragma: no cover - import guard, not logic
    sys.exit("control plane needs: pip install -r requirements-control-plane.txt")

import accounts_auth
import account_context
import job_admission
import simple_status
import job_queue
import scheduled_runs
import job_supervisor
import ai_diagnostics
import control_plane_db as cpdb
import join_codes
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
    days: int = Field(default=2, ge=1, le=90)
    # Who moves the mail, as for a migration. None = split whenever Gmail is in the run: the engine moves
    # only mail carrying a Drive link (rewritten, held link mail retried once its file exists) and the
    # DMS the rest. A delta without it moved every new message by the engine (a. -> b., 8 Dec 2026) and
    # never retried a held link mail.
    mail_mode: Literal["engine", "dms", "split"] | None = None
    # Which migration to run against. None means the caller's own account,
    # which is what a tenant self-serving always wants; the console sends the
    # id of the migration on screen, because a superadmin is usually looking
    # at somebody else's.
    account_id: int | None = None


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
    if job_name != "migrate" or not kinds:
        return kinds
    selected = [argv[i + 1] if i + 1 < len(argv) else "" for i, arg in enumerate(argv) if arg == "--user"]
    selected.extend(arg.partition("=")[2] for arg in argv if arg.startswith("--user="))
    if selected:
        # Persisted queue and admission rows may still carry tenant-wide follow-ons.
        return [kind for kind in kinds if kind.startswith("tally@") and set(_follow_users(kind)) == set(selected)]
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
    for kind in _job_follow_ons(row["job_name"], row["argv"], row["then"]):
        try:
            _follow_on(kind, row["account_id"])
        except Exception as exc:      # noqa: BLE001 - one failing does not block the next
            print(f"follow-on {kind!r} after reattached {row['job_name']!r} failed: {exc}", flush=True)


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
            nodes = await _off_loop(cpdb.fleet)
            public = await _off_loop(cpdb.open_public_shares, "target")

            # One payload per watching tenant. Built from that account's own
            # ledger and delivered only to its own sockets -- the previous
            # single frame carried one account's per-user progress to every
            # browser connected to this control plane.
            for account_id in await HUB.accounts():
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


@app.post("/api/v2/auth/signup")
async def auth_signup(body: SignupRequest, response: Response):
    if not await _off_loop(_signup_open):
        raise HTTPException(
            403, "this Bitport install is not open for signup -- accounts "
                 "are created by an administrator")
    try:
        account_id = await _off_loop(
            accounts_auth.create_account, body.email, body.password, body.name, body.plan)
    except accounts_auth.AccountError as exc:
        raise HTTPException(400, str(exc))
    token = await _off_loop(accounts_auth.create_session, account_id)
    _set_session_cookie(response, token)
    return {"ok": True, "accountId": account_id}


@app.post("/api/v2/auth/login")
async def auth_login(body: LoginRequest, response: Response):
    account_id = await _off_loop(accounts_auth.authenticate, body.email, body.password)
    if account_id is None:
        # Same message for "no such email", "wrong password" AND "locked" --
        # a distinguishing error lets a login form enumerate registered
        # emails one guess at a time, and "this account is locked" confirms
        # an account exists just as loudly as "wrong password" would.
        #
        # The cost is a legitimate user who is locked out gets no
        # explanation, so the reason is logged here instead: the operator
        # can see it, the internet cannot.
        try:
            held = await _off_loop(accounts_auth.login_locked_for, body.email)
            if held:
                log.warning("login refused: %s is locked for another %ss",
                            body.email, held)
        except Exception:      # noqa: BLE001 - never fail a login on logging
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        raise HTTPException(401, "wrong email or password")
    token = await _off_loop(accounts_auth.create_session, account_id)
    _set_session_cookie(response, token)
    return {"ok": True, "accountId": account_id}


@app.post("/api/v2/auth/logout")
async def auth_logout(response: Response, bp_session: str = Cookie(default="")):
    if bp_session:
        await _off_loop(accounts_auth.delete_session, bp_session)
    response.delete_cookie(SESSION_COOKIE)
    return {"ok": True}


@app.get("/api/v2/auth/me")
async def auth_me(op: Operator = Depends(operator)):
    if op.login_id is None:
        raise HTTPException(401, "not signed in")
    account = await _off_loop(accounts_auth.get_account, op.login_id)
    if account is None:  # session outlived the account row somehow
        raise HTTPException(401, "not signed in")
    return {"id": account["id"], "email": account["email"],
            "name": account["name"], "plan": account["plan"],
            "created_at": account["created_at"],
            "subscription_active": bool(account["subscription_active"]),
            "is_superadmin": bool(account["is_superadmin"]),
            "seed_enabled": bool(account["seed_enabled"]),
            # The migration this request was about (the switcher's choice, or the login's own).
            "migration_id": op.account_id}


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


@app.get("/api/v2/admin/accounts")
async def admin_list_accounts(op: Operator = Depends(operator)):
    require_superadmin(op)
    return await _off_loop(accounts_auth.list_accounts)


class CreateAccount(WriteAction):
    email: str = Field(min_length=3)
    password: str = Field(min_length=8, exclude=True)     # never in the audit log
    name: str = Field(min_length=2)
    plan: str = "trial"


@app.post("/api/v2/admin/accounts")
async def admin_create_account(body: CreateAccount, op: Operator = Depends(operator)):
    """An account for a new tenant pair. The Setup Wizard always configures the
    signed-in account, so a second client's pair needs an account of its own -- and
    with sign-up closed once an install has one, nothing in the UI could make one."""
    def _create() -> tuple[bool, str]:
        try:
            aid = accounts_auth.create_account(body.email, body.password, body.name, body.plan)
        except accounts_auth.AccountError as exc:
            return False, str(exc)
        return True, f"created account {aid} ({body.email.strip().lower()})"
    return await _gated(op, "admin.create_account", body, f"account:{body.email.strip().lower()}",
                        _create, extra_check=require_superadmin)


class ApproveComplete(WriteAction):
    account_id: int | None = None


@app.get("/api/v2/gcloud/identities")
async def gcloud_identities(op: Operator = Depends(operator)):
    """Which gcloud sign-ins this box holds -- so a stale one is visible, not found."""
    require_superadmin(op)
    import gcloud_signout
    return {"identities": await _off_loop(gcloud_signout.held)}


@app.post("/api/v2/migrations/approve")
async def approve_migration_complete(body: ApproveComplete, op: Operator = Depends(operator)):
    """The operator's sign-off that a migration is finished -- and with it every gcloud
    sign-in on this box revoked (gcloud_signout): a tenant admin's must not outlive
    the migration it was for. The audit log is the record of the approval."""
    import gcloud_signout
    aid = body.account_id or op.account_id

    def _approve() -> tuple[bool, str]:
        if [j for j in job_admission.list_active() if j.get("account_id") == aid]:
            return False, "a job of this account is still running -- approve once it ends"
        using = gcloud_signout.busy()
        if using:
            return False, f"a setup is using a gcloud sign-in right now ({using}) -- approve once it ends"
        import lifecycle
        gone = gcloud_signout.sign_out_all()
        st = lifecycle.approve(aid, op.name)
        # Project creation setup turned on is turned off again now -- by itself where an
        # admin login was kept; a government tenant's never is, so its card asks.
        restoring = [f'{p["name"]} on {p["domain"]}' for p in _project_creation_owed(aid)
                     if _restore_project_creation(aid, p["side"], "", p["setting"]) is None]
        return True, (f"migration for account {aid} approved as complete; teardown due "
                      f"{st.get('teardown_due_at') or '--'}; gcloud signed out of: "
                      + (", ".join(gone) if gone else "nothing -- no sign-in was held")
                      + (f"; turning back off: {', '.join(restoring)}"
                         if restoring else ""))
    return await _gated(op, "migration.approve_complete", body, f"account:{aid}", _approve,
                        extra_check=require_superadmin)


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


@app.post("/api/v2/project-creation/restore")
async def project_creation_restore(body: RestoreProjectCreation, op: Operator = Depends(operator)):
    """Turn a tenant's project creation back off -- setup turned it on for the migration."""
    require_admin(op)
    aid = _resolve_account(body, op)

    def _go() -> tuple[bool, str]:
        why = _restore_project_creation(aid, body.side, body.admin_password, body.setting)
        return (False, why) if why else (True, f"turning {body.setting.replace('_', ' ')} back off ({body.side})")
    return await _gated(op, "project_creation.restore", body, body.side, _go)


class ExactCopy(WriteAction):
    account_id: int | None = None
    on: bool


@app.get("/api/v2/setup/exact-copy")
async def exact_copy_view(account_id: int | None = None, op: Operator = Depends(operator)):
    """Whether this migration's government source may be copied server-side
    (config.government_exact_copy). Not a government source: not applicable."""
    require_reader(op)
    aid = account_id if account_id is not None else op.account_id
    _require_account_access(aid, op)
    import config
    import domain_guard
    src = (accounts_auth.get_tenant_config(aid, "source") or {}).get("domain") or ""
    return {"government": domain_guard.is_government(src), "domain": src,
            "on": config.government_exact_copy(aid)}


@app.post("/api/v2/setup/exact-copy")
async def exact_copy_set(body: ExactCopy, op: Operator = Depends(operator)):
    """Switch exact (server-side) copies from a government source on or off. Takes effect
    on the grant only once the source is set up again: on adds `drive`, off rewrites it
    read-only (full_setup's too-wide rule)."""
    require_admin(op)
    aid = _resolve_account(body, op)
    import config
    import domain_guard
    src = (accounts_auth.get_tenant_config(aid, "source") or {}).get("domain") or ""

    def _go() -> tuple[bool, str]:
        if not domain_guard.is_government(src):
            return False, f"{src or 'this source'} is not a government domain; nothing to switch"
        path = config.read_only_flag(aid)        # exact copies are on unless this file is there
        if not body.on:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(f"{op.name} {datetime.now(_dt.timezone.utc).isoformat()}\n")
        elif os.path.exists(path):
            os.remove(path)
        return True, (f"exact copies {'on' if body.on else 'off'} for {src}; set the source up "
                      f"again to {'add Drive copy to' if body.on else 'take Drive copy off'} its grant")
    return await _gated(op, "exact_copy.set", body, src, _go)


@app.get("/api/v2/lifecycle")
async def lifecycle_view(account_id: int | None = None, op: Operator = Depends(operator)):
    """Where this pair is in its end of life, and exactly what its teardown will do."""
    require_reader(op)
    import lifecycle
    aid = account_id if (account_id and op.is_superadmin) else op.account_id

    def _read() -> dict:
        return {"accountId": aid, "state": lifecycle.state(aid) if aid else {},
                "plan": lifecycle.plan(aid) if aid else [],
                "projectCreation": _project_creation_owed(aid),
                "teardownDays": lifecycle.TEARDOWN_DAYS}
    return await _off_loop(_read)


@app.post("/api/v2/lifecycle/undo")
async def lifecycle_undo(body: ApproveComplete, op: Operator = Depends(operator)):
    """Take an approval back -- a re-run is wanted -- so no teardown is due."""
    import lifecycle
    aid = body.account_id or op.account_id

    def _undo() -> tuple[bool, str]:
        return (True, f"approval for account {aid} taken back; no teardown is due") \
            if lifecycle.undo(aid) else (False, "nothing to undo: not approved, or already torn down")
    return await _gated(op, "migration.undo_approval", body, f"account:{aid}", _undo,
                        extra_check=require_superadmin)


@app.post("/api/v2/admin/accounts/{account_id}/subscription")
async def admin_set_subscription(account_id: int, body: SetSubscription,
                                 op: Operator = Depends(operator)):
    def _set() -> tuple[bool, str]:
        accounts_auth.set_subscription_active(account_id, body.active)
        return True, f"subscription_active={body.active}"
    return await _gated(op, "admin.set_subscription", body,
                        f"account:{account_id}", _set, extra_check=require_superadmin)


@app.post("/api/v2/admin/accounts/{account_id}/seed")
async def admin_set_seed_enabled(account_id: int, body: SetSeedEnabled,
                                 op: Operator = Depends(operator)):
    def _set() -> tuple[bool, str]:
        accounts_auth.set_seed_enabled(account_id, body.enabled)
        return True, f"seed_enabled={body.enabled}"
    return await _gated(op, "admin.set_seed_enabled", body,
                        f"account:{account_id}", _set, extra_check=require_superadmin)


class SetPairLimit(WriteAction):
    limit: int = Field(ge=1, le=1000)


@app.post("/api/v2/admin/accounts/{account_id}/pair-limit")
async def admin_set_pair_limit(account_id: int, body: SetPairLimit,
                               op: Operator = Depends(operator)):
    """How many migrations a login may hold, its own included."""
    def _set() -> tuple[bool, str]:
        accounts_auth.set_pair_limit(account_id, body.limit)
        return True, f"pair_limit={body.limit}"
    return await _gated(op, "admin.set_pair_limit", body,
                        f"account:{account_id}", _set, extra_check=require_superadmin)


class OpenMigration(WriteAction):
    name: str = Field(default="", max_length=120)


@app.post("/api/v2/migrations")
async def open_migration(body: OpenMigration, op: Operator = Depends(operator)):
    """A new, empty migration owned by the signed-in login -- its own keys, ledger
    and jobs -- so a second pair never displaces the first. Refused at the login's
    pair_limit (superadmins: none)."""
    require_login(op)
    made: dict = {}

    def _open() -> tuple[bool, str]:
        try:
            made["id"] = accounts_auth.create_migration(op.login_id, body.name,
                                                        op.is_superadmin)
        except accounts_auth.AccountError as exc:
            return False, str(exc)
        return True, f"migration {made['id']} opened"
    resp = await _gated(op, "migration.open", body, body.name or None, _open)
    return JSONResponse({**json.loads(resp.body), "accountId": made.get("id")},
                        status_code=resp.status_code)


class DeleteAccount(WriteAction):
    confirm_email: str


@app.post("/api/v2/admin/accounts/{account_id}/delete")
async def admin_delete_account(account_id: int, body: DeleteAccount,
                               op: Operator = Depends(operator)):
    """A throwaway account, gone -- done by hand over SSH some twenty times. Only an
    account that holds nothing: no tenant set up, no job, not a superadmin."""
    def _delete() -> tuple[bool, str]:
        acct = accounts_auth.get_account(account_id)
        if not acct:
            return False, "no such account"
        if body.confirm_email.strip().lower() != (acct.get("email") or "").lower():
            return False, "type the account's email to confirm"
        if account_id == op.login_id or acct.get("is_superadmin"):
            return False, "a superadmin account, or your own, is not deleted from here"
        if accounts_auth.owned_migrations(account_id):
            return False, "it owns migrations -- delete those first"
        if any((accounts_auth.get_tenant_config(account_id, side) or {}).get("domain")
               for side in ("source", "target")):
            return False, "it has a tenant set up -- remove that setup first (Identities)"
        if [j for j in job_admission.list_active() if j.get("account_id") == account_id]:
            return False, "it has a job running"
        accounts_auth.delete_account(account_id)
        return True, f"deleted account {account_id} ({acct.get('email')})"
    return await _gated(op, "admin.delete_account", body, f"account:{account_id}",
                        _delete, extra_check=require_superadmin)


# Jobs that only read a ledger; anything else may rewrite a user's markers under us.
_READ_ONLY_JOBS = frozenset({"verify-tenant", "user-tally", "tally", "discover"})


def _ledger_writer_running(account_id: int | None) -> list[str]:
    return [j["job_name"] for j in job_admission.list_active()
            if j.get("account_id") == account_id and j.get("job_name") not in _READ_ONLY_JOBS]


@app.get("/api/v2/rate-ceilings/{account_id}")
async def rate_ceilings(account_id: int, op: Operator = Depends(operator)):
    """The per-project rate each tenant side has proven it can take (rate_limiter_ceiling)
    -- a fresh run starts there instead of the configured guess."""
    require_login(op)
    _require_account_access(account_id, op)

    def _read() -> list[dict]:
        path = _account_db_path(account_id)
        if not path or not os.path.isfile(path):
            return []
        with cpdb.ro(path) as conn:
            try:
                return [dict(r) for r in conn.execute(
                    "SELECT tenant, ceiling, updated_at FROM rate_limiter_ceiling ORDER BY tenant")]
            except sqlite3.Error:
                return []
    return {"accountId": account_id, "ceilings": await _off_loop(_read)}


class ForgetCeiling(WriteAction):
    tenant: str


@app.post("/api/v2/rate-ceilings/{account_id}/forget")
async def forget_rate_ceiling(account_id: int, body: ForgetCeiling,
                              op: Operator = Depends(operator)):
    """Drop a learned ceiling, so the next run discovers it again from the configured
    guess. Live, one learned from a per-user 403 (not a project limit) capped a run."""
    _require_account_access(account_id, op)

    def _forget() -> tuple[bool, str]:
        path = _account_db_path(account_id)
        if not path or not os.path.isfile(path):
            return False, "this account has no migration ledger yet"
        from db import MigrationDB
        db = MigrationDB(path)
        try:
            with db.write() as conn:
                n = conn.execute("DELETE FROM rate_limiter_ceiling WHERE tenant=?",
                                 (body.tenant,)).rowcount
        finally:
            db.close()
        return (n > 0), (f"forgot the learned {body.tenant} ceiling; the next run starts "
                         "from the configured guess" if n else f"nothing learned for {body.tenant}")
    return await _gated(op, "rate_ceiling.forget", body, f"account:{account_id}", _forget)


class ReopenUser(WriteAction):
    account_id: int | None = None
    source_email: str
    # [] reopens the whole user: status back to PENDING, every marker cleared.
    services: list[str] = []


@app.post("/api/v2/users/reopen")
async def reopen_user_services(body: ReopenUser, op: Operator = Depends(operator)):
    """main.py reopen-service for one user -- or, with no services named, the whole
    user (db.reopen_identity): the next migrate genuinely reattempts what it would
    otherwise skip as done."""
    account_id = body.account_id if body.account_id is not None else op.account_id
    _require_account_access(account_id, op)

    def _reopen() -> tuple[bool, str]:
        busy = _ledger_writer_running(account_id)
        if busy:
            return False, f"{', '.join(busy)} is running on this account; reopen once it ends"
        path = _account_db_path(account_id)
        if not path or not os.path.isfile(path):
            return False, "this account has no migration ledger yet"
        from db import MigrationDB
        db = MigrationDB(path)
        try:
            email = body.source_email.strip().lower()
            if not db.conn.execute("SELECT 1 FROM identity_map WHERE source_email=?",
                                   (email,)).fetchone():
                return False, f"{email} is not in this account's identity map"
            asked = {x.strip() for x in body.services if x.strip()}
            if not asked:
                db.reopen_identity(email)
                return True, f"reopened {email} whole: PENDING, every service to be reattempted"
            done = db.services_done(email)
            if not asked <= done:
                return False, (f"{email} has {', '.join(sorted(done)) or 'no service'} marked done; "
                               f"reopen only those")
            db.set_services_done(email, done - asked)
        finally:
            db.close()
        return True, f"reopened {', '.join(sorted(asked))} for {email}; the next migrate reattempts them"
    return await _gated(op, "user.reopen", body, f"user:{body.source_email}", _reopen)


# ======================================================================
# Read endpoints
# ======================================================================
@app.get("/api/v2/fleet")
async def get_fleet(op: Operator = Depends(operator)):
    require_reader(op)
    return await _off_loop(cpdb.fleet)


@app.get("/api/v2/active-jobs")
async def get_active_jobs(op: Operator = Depends(operator)):
    require_reader(op)
    """Every job_admission.py admission right now, across every account --
    the account-scoped views (webui.py's per-account Job, full_setup_status's
    ps scan) each only ever show the calling account's own job, so a
    capacity refusal caused by a DIFFERENT account's run was invisible to
    everyone else. This is the one place that actually knows."""
    rows = await _off_loop(job_admission.list_active)
    # A Repair is a thread in this process, not an admitted job, so it was on no
    # list at all (live, 2026-10-23: "where is the running job?"). Listed with its
    # current step and no pid: a Stop would signal this server, never the repair.
    for aid, prog in list(_REPAIR_PROGRESS.items()):
        t = _REPAIR_THREADS.get(aid)
        if t is not None and t.is_alive():
            rows = list(rows) + [{"account_id": aid, "job_name": "repair", "pid": None,
                                  "started_at": prog.get("startedAt"), "progress": dict(prog)}]
    if op.login_id is not None and not op.is_superadmin:      # a signed-in client; the operator's own token is not one
        # A capacity refusal caused by someone else's run still has to be explainable, so the row stays;
        # its pid and its step (which names users and files of that tenant) do not.
        mine = {op.account_id, op.login_id, *accounts_auth.owned_migrations(op.login_id)} - {None}
        rows = [r if r.get("account_id") in mine else
                {k: v for k, v in r.items() if k not in ("pid", "progress")} for r in rows]
    return rows


@app.get("/api/v2/simple")
async def simple_status_json(op: Operator = Depends(operator)):
    """Everything the /simple page shows, from local data only, cached 15 s per account."""
    require_reader(op)
    if op.is_superadmin or op.login_id is None:      # login_id None: the operator's own token path
        ids = None
    else:
        ids = {op.login_id, *accounts_auth.owned_migrations(op.login_id)}
    return await _off_loop(simple_status.summary, ids)


@app.get("/simple")
@app.get("/api/v2/simple/page")   # reaches the API through the existing /api/v2 proxy rule; /simple needs Caddy's new line
async def simple_status_page(op: Operator = Depends(operator)):
    """Same gate as the JSON it fetches: a signed-in session (the cookie rides a plain navigation)."""
    require_reader(op)
    return HTMLResponse(simple_status.PAGE)


@app.get("/api/v2/users")
async def get_users(op: Operator = Depends(operator)):
    require_reader(op)
    ledger = _ledger_for(op)
    if ledger is None:
        return []
    return await _off_loop(cpdb.user_progress, ledger)


@app.get("/api/v2/failures")
async def get_failures(limit: int = 200, source_user: str | None = None,
                       op: Operator = Depends(operator)):
    require_reader(op)
    ledger = _ledger_for(op)
    if ledger is None:
        return []
    return await _off_loop(cpdb.failure_feed, limit, source_user, ledger)


@app.get("/api/v2/forensics/{source_user}/{item_id}")
async def get_forensics(source_user: str, item_id: str,
                        op: Operator = Depends(operator)):
    require_reader(op)
    ledger = _ledger_for(op)
    if ledger is None:
        return {}
    return await _off_loop(cpdb.forensic_detail, source_user, item_id,
                           ledger)


@app.get("/api/v2/public-shares")
async def get_public_shares(tenant: str = "target",
                            op: Operator = Depends(operator)):
    require_reader(op)
    return await _off_loop(cpdb.open_public_shares, tenant)


@app.get("/api/v2/actions")
async def get_actions(limit: int = 100,
                      op: Operator = Depends(operator)):
    require_reader(op)
    return await _off_loop(cpdb.recent_actions, limit)


@app.get("/api/v2/whoami")
async def whoami(op: Operator = Depends(operator)):
    return op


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
                                stdin=subprocess.DEVNULL, env=env)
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
                                stdin=subprocess.DEVNULL, env=env)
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
            run_watch.record_finished(account_id, job_name, rc, proc.pid, started_at=admitted_at or started)
        except Exception as exc:      # noqa: BLE001 - recording must never block the release
            print(f"could not record the exit of {job_name!r}: {exc}", flush=True)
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
            for kind in followups:
                try:
                    _follow_on(kind, account_id)
                except Exception as exc:      # noqa: BLE001 - never wedge the next job
                    print(f"follow-on {kind!r} after {job_name!r} failed: {exc}", flush=True)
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
        if rc == 0 and not verify_repair_first:
            for kind in followups:
                try:
                    _follow_on(kind, account_id)
                except Exception as exc:      # noqa: BLE001 - one follow-on must never wedge the waiter,
                    print(f"follow-on {kind!r} after {job_name!r} failed: {exc}", flush=True)  # or block the next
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


def _adminless_mail_mode(account_id: int, mode: str | None) -> str | None:
    """Adminless: Google's import (DMS) needs the source's admin, so every message goes by the engine."""
    from config import Settings
    return "engine" if Settings(account_id=account_id).source_auth == "user" else mode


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
    from config import Settings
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
    from config import Settings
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

    if require_clean:
        # Per user, not all or nothing (operator, 13 Nov 2026): dms_pipeline holds back only a user whose
        # mail the DMS could carry unrewritten (unfinished, failed link mail, new mail with a Drive link)
        # and starts the rest -- one user no longer holds every mailbox. What stays here: nobody finished.
        p = _migration_progress(account_id)
        if not p["done"] and not p.get("awaitingDms", 0):
            return decline("no user finished")
    st = Settings(account_id=account_id)
    if not (st.source_domain and st.target_admin):
        return decline("the account has no source domain or target admin set")
    env = webui._dms_env(account_id)
    if not env.get("DWD_PASSWORD"):
        # It used to launch anyway: a sign-in browser on a headless box, 200s
        # waiting for a human who could not see it, then exit 1 (incident #6).
        # Say what is missing where an operator looks instead.
        return decline("it needs a human: there is no Admin console login for the target "
                       f"admin ({st.target_admin}). Put DWD_PASSWORD_TARGET (and DWD_EMAIL if "
                       f"it is not {st.target_admin}) in {webui.DWD_ENV_FILE}, mode 600, then "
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


def _discover_when_mapped(proc, account_id: int | None) -> None:
    """After a detached identity-map build ends cleanly, index the source it just mapped."""
    from config import Settings
    if proc.wait() != 0:
        return
    st = Settings(account_id=account_id)
    ok, detail = _start_discovery(account_id, st.source_domain or "", st.target_domain or "")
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


def _start_tally_after_repair(account_id: int | None, users: list[str] | None = None) -> tuple[bool, str]:
    """Count the requested users once the run and any preceding repair are over.

    A selected-user follow-on counts only. Tally autofix can launch an account-wide
    repair, so only the full-account follow-on can invoke it.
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
        ok, detail = _run_admitted(argv, account_id, "user-tally",
                                   then="tally_fix" if users is None else None)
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
    from config import Settings
    from auth import AuthManager
    from db import MigrationDB
    import repair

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


def _dispatch_verification_repairs():
    from db import MigrationDB
    import verification_repairs
    if job_queue.waiting():
        return  # operator requests take priority over historical backfill
    if verification_repairs.deploy_pending():
        return  # a deploy is waiting for an idle box: start nothing that would hold it for hours
    for acct in accounts_auth.list_accounts():
        aid = acct.get("id") if isinstance(acct, dict) else acct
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
            users = verification_repairs.due_users(d)[:BACKLOG_USERS]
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


VERIFY_AFTER_DMS_SERVICES = "drive,gmail,calendar,contacts,tasks"      # Chat is out of scope by default


def _start_verify_after_dms(account_id: int | None) -> tuple[bool, str]:
    """After the DMS reports zero failed emails: a verify of every item of every user, each user repaired
    as it is checked (operator, 13 Nov 2026: report AND repair, with its progress shown). Its own admitted
    job, named verify, so the Jobs page shows it and its [n/total] progress; repairs are switched on for
    the account first, by the operator's standing choice -- a later pause from the UI still holds."""
    from db import MigrationDB
    import verification_repairs
    d = MigrationDB(_account_db_path(account_id))
    try:
        # Not while link mail is still owed its delivery or rewrite: on 7 Dec 2026 (a. -> b.) this verify started over
        # 9,234 refused link emails, read stale differences for every held user, and was stopped by hand. The next DMS
        # to finish (after the rerun clears them) starts it.
        owed = d.conn.execute("SELECT COUNT(*) FROM audit_log WHERE item_type='message' AND status='FAILED_SPLIT'").fetchone()[0]
        if owed:
            log.info("verify after the DMS (account %s) waits: %d link email(s) still to be delivered or rewritten",
                     account_id, owed)
            return False, f"waits: {owed} link email(s) still to be delivered or rewritten; a rerun of mail clears them"
        verification_repairs.enable(d, operator=True)
    finally:
        d.close()
    argv = [PY, "verify_sample.py"] + _account_argv(account_id) + [
        "--services", VERIFY_AFTER_DMS_SERVICES, "--limit", "0", "--repair-after-user"]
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
    elif kind == "verify-after-dms":
        _start_verify_after_dms(account_id)
    elif kind == "parity-gate":
        import parity_gate
        verdict = parity_gate.record(account_id, _account_db_path(account_id))["verdict"]
        log.info("parity gate for account %s: %s", account_id, verdict)
    elif kind.split("@")[0] == "tally":
        _start_tally_after_repair(account_id, _follow_users(kind))
    elif kind.split("@")[0] == "tally_fix":
        _fix_after_tally(account_id, _follow_users(kind))


@app.post("/api/v2/migrate/start")
async def migrate_start(body: StartMigration, op: Operator = Depends(operator)):
    # The migration being looked at, not the operator's own account -- the
    # same fix the delta endpoint needed, and for the same reason: a
    # superadmin pressing this on somebody else's page would otherwise
    # migrate into an empty account of their own and report success.
    account_id = _resolve_account(body, op)
    body.mail_mode = _adminless_mail_mode(account_id, body.mail_mode)

    # Resolved once and written back, so the audit row and the DMS follow-on below both see
    # what this run actually does rather than "not said".
    body.mail_mode = body.mail_mode or _default_mail_mode(body)
    # server_side is the default (operator, 2026-11-01): no bytes cross this host, so a slow or
    # unreliable line can't bound a run. The benchmark's winner still sets the MAIL mode above;
    # an operator who names a transfer mode keeps it.
    if not body.transfer_mode:
        body.transfer_mode = "server_side"
    if body.sample is not None and body.mail_mode != "engine":
        # Split leaves the rest of the mail to the DMS and dms takes all of it, so
        # either way the mail could not be compared one to one -- the reason to
        # take a sample at all.
        raise HTTPException(400, "a sample moves its mail through this tool; "
                                 f"mail_mode {body.mail_mode!r} would leave it to the DMS")
    from config import Settings
    if not body.dry_run:
        # Never refuses on a number it could not read -- only on a known 0 or a known shortfall.
        import tenant_capacity
        try:
            st = Settings(account_id=account_id)
            tgt, src = await asyncio.gather(_off_loop(tenant_capacity.read, st, "target"),
                                            _off_loop(tenant_capacity.read, st, "source"))
            why = tenant_capacity.refusal(tgt, src, whole_tenant=not body.users and not body.sample)
        except Exception:      # noqa: BLE001 - advisory
            why = None
        if why:
            raise HTTPException(409, f"Not started: {why}.")
        # The host and the pair, asked before anything starts (start_checks.py): disk, route to Google, an
        # upgrade in flight, the DMS login, readiness of both tenants. A failure is named, nothing launches.
        import start_checks as preflight
        try:
            st = Settings(account_id=account_id)
            rows = await _off_loop(lambda: preflight.check(
                st, needs_dms=body.mail_mode in ("split", "dms") and body.dms_after and not body.users
                and body.sample is None))
            why = preflight.refusal(rows)
        except Exception as exc:      # noqa: BLE001 - a broken check never costs a start
            log.warning("preflight could not run: %s", exc)
            why = None
        if why:
            raise HTTPException(409, f"Not started: {why}.")
    services, env, ordered = _mail_plan(body.services, body.mail_mode,
                                        Settings(account_id=account_id).rewrite_drive_links)
    if body.sample is not None:
        env = {**(env or os.environ), "SAMPLE_LIMIT": str(body.sample)}
        ordered = True      # Drive first, so links in the sampled mail can resolve
    if body.transfer_mode == "move" and (body.confirm_move or "").strip().upper() != "MOVE":
        raise HTTPException(400, "a move takes every Drive file out of the source -- "
                                 "type MOVE to confirm")
    if body.transfer_mode == "adaptive":
        selected=Settings(account_id=account_id)
        from transfer_policy import SANDBOX
        if (selected.source_domain.lower(),selected.target_domain.lower()) != SANDBOX:
            raise HTTPException(400,"Adaptive transfer is currently limited to the s. to t. sandbox")
    if body.transfer_mode:
        env = {**(env or os.environ), "TRANSFER_MODE": body.transfer_mode}
    if body.redo_links:
        env = {**(env or os.environ), "REDO_UNREWRITTEN_LINKS": "true", "REWRITE_DRIVE_LINKS": "true"}
    if body.mail_link_scan and body.mail_mode == "split":
        env = {**(env or os.environ), "MAIL_LINK_SCAN": body.mail_link_scan}
    env = _tuning_env(body, env)
    if body.record_phases or "RUN_RECORD_SCOPED" in (env or os.environ):
        env = {**(env or os.environ), "RUN_RECORD_SCOPED": "true" if body.record_phases else "false"}
    left_off: list[str] = []
    if not body.dry_run:
        left_off += await _off_loop(_apis_for_the_run, account_id)
    if body.full_fidelity and not body.dry_run:
        import fidelity
        try:
            st = Settings(account_id=account_id)
            import scope_guard
            extra, left_off_p = await _off_loop(
                fidelity.plan, st, fidelity.probe_for(st),
                lambda tenant: scope_guard.can_repair(st, tenant))
            left_off += left_off_p
        except Exception as exc:      # noqa: BLE001 - never blocks the launch itself
            extra = {}
            left_off += [f"full fidelity not checked ({exc}); optional passes stay off"]
        if extra:
            env = {**(env or os.environ), **extra}
    argv = [PY, "main.py"] + _account_argv(account_id)
    if body.dry_run:
        argv.append("--dry-run")
    argv += ["migrate", "--services", ",".join(services)]
    if ordered:
        argv.append("--ordered")
    if body.sample is not None:
        # The run checks itself when it ends, on the server, with nobody watching.
        argv.append("--verify-after")
    for u in body.users:
        argv += ["--user", u]
    target = ",".join(body.users) if body.users else "ALL"
    # env only when there is one (split): every other mode calls exactly as it
    # always did.
    # The DMS: after a clean split run (the mail it owes is only correct once the engine has
    # moved the link mail), beside a dms run (it moves all the mail, nothing waits on it). Only
    # for a whole-tenant, real run -- a sample or a few users leave most mail unmoved either way.
    dms = body.dms_after and not body.dry_run and not body.users and body.sample is None
    # Account-wide repair belongs to runs without a user filter. Selected-user runs
    # can still tally those users, with no autofix. When DMS follows, it tallies once
    # Google's import finishes so the tally does not read the mail as short.
    dms_follows = dms and body.mail_mode == "split"
    then = (["repair"] if not body.dry_run and not body.users else []) + (["dms"] if dms_follows else [])
    if not body.dry_run and not dms_follows and body.sample is None:
        then.append(_tally_follow("tally", body.users or None))
    beside = dms and body.mail_mode == "dms"

    def launch() -> tuple[bool, str]:
        kw = {"env": env} if env else {}
        ok, detail = _run_admitted(argv, account_id, "migrate", **kw, **({"then": then} if then else {}))
        if ok and beside:
            d_ok, d_detail = _start_dms(account_id, require_clean=False,
                                        why="started automatically alongside a mail_mode=dms migration")
            detail += f"; DMS {'started' if d_ok else 'not started'}: {d_detail}"
        if ok and left_off:
            detail += "; " + "; ".join(left_off)
        return ok, detail
    return await _gated(op, "migrate.start", body, target, launch)


def _ledger_path(account_id: int | None) -> str:
    from config import Settings
    return Settings(account_id=account_id).db_path


def _history_view(account_id: int | None, limit: int = 200) -> dict:
    """Every run this account has ever had -- migrate, delta, seed, reset, wipe,
    full-setup, verify, tally, dms, trim-filler, repair -- newest first.

    Almost all of it comes from run_watch.list_runs: every job that has ever passed
    through job admission registers in run_events regardless of which process
    launched it (see CLAUDE.md), so nothing here had to change for webui.py's own
    jobs to show up. repair is the one exception -- _start_repair runs as a plain
    background thread rather than an admitted subprocess, so it keeps its own small
    table (repair_runs, in the account's own ledger) instead; merged in here rather
    than changing how repair is launched.
    """
    import run_watch
    runs = run_watch.list_runs(account_id, limit=limit)
    path = _ledger_path(account_id)
    if os.path.isfile(path):
        try:
            with cpdb.ro(path) as conn:
                for r in conn.execute(
                        "SELECT started_at, finished_at, summary, error FROM repair_runs "
                        "ORDER BY id DESC LIMIT ?", (limit,)).fetchall():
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
    return {"accountId": account_id, "runs": runs[:limit]}


def _verification_view(account_id: int | None) -> dict:
    """Every user's last one-to-one verification, from that account's own ledger, through a
    true read-only connection so polling this never contends with a running migration for
    the ledger's write lock. The rollup itself is db.verification_rollup -- shared with
    MigrationDB.one_to_one_summary (the run report's own source) so the two can never
    disagree about the same ledger.

    A user the checker has never looked at is NOT_VERIFIED -- not "fine": a page that
    showed nothing for them would read as a pass."""
    from config import Settings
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


@app.get("/api/v2/one-to-one")
async def one_to_one_status(account_id: int | None = None, op: Operator = Depends(operator)):
    """What the one-to-one verifier last found for each user of this account. It runs on
    its own as each user finishes; see main.migrate_user."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"accountId": None, "users": [], "totals": {}, "onComplete": True, "perService": 25}
    _require_account_access(aid, op)
    return await _off_loop(_verification_view, aid)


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


@app.get("/api/v2/repair-policy")
async def repair_policy(account_id: int | None = None, op: Operator = Depends(operator)):
    """Whether this account's findings are repaired on their own when it is idle
    (verification_repairs; api_server._dispatch_verification_repairs)."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"accountId": None, "enabled": False}
    _require_account_access(aid, op)
    return {"accountId": aid, "enabled": await _off_loop(_repair_policy, aid)}


@app.post("/api/v2/repair-policy")
async def set_repair_policy(body: SetRepairPolicy, op: Operator = Depends(operator)):
    """Pause or resume automatic repairs for one account. Pausing stops new repairs from
    being started; one already running finishes its user."""
    aid = _resolve_account(body, op)

    def go():
        now = _repair_policy(aid, body.enabled)
        return now == body.enabled, f"automatic repairs {'on' if now else 'paused'}"
    return await _gated(op, "repair-policy." + ("resume" if body.enabled else "pause"), body,
                        f"account {aid}", go)


@app.get("/api/v2/parity-gate")
async def parity_gate_view(account_id: int | None = None, op: Operator = Depends(operator)):
    """The parity gate's verdict for this migration, computed now from the ledger (read-only): PARITY,
    NOT_PARITY or UNVERIFIED, what fails it by kind, what is accepted, what was not migrated and why."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"accountId": None, "verdict": "UNVERIFIED", "users": 0}
    _require_account_access(aid, op)

    def read():
        import parity_gate
        path = _ledger_path(aid)
        if not os.path.isfile(path):
            return {"accountId": aid, "verdict": "UNVERIFIED", "users": 0, "usersAtParity": 0,
                    "unverified": [], "differences": [], "accepted": [], "remainder": []}
        with cpdb.ro(path) as conn:
            result = parity_gate.assess(conn, parity_gate._accepted_list(), parity_gate._dms_failed(aid))
        kinds = {}
        for d in result["differences"]:
            k = kinds.setdefault(d["kind"], {"kind": d["kind"], "how": d["how"], "count": 0, "users": set()})
            k["count"] += 1
            k["users"].add(d["user"])
        result["differenceKinds"] = sorted(({**k, "users": sorted(k["users"])} for k in kinds.values()),
                                           key=lambda k: -k["count"])
        result["differences"] = result["differences"][:50]     # the kinds carry the totals
        result.pop("perUser", None)
        return {"accountId": aid, **result}
    return await _off_loop(read)


@app.get("/api/v2/known-issues")
async def known_issues_view(account_id: int | None = None, op: Operator = Depends(operator)):
    """Every kind of one-to-one finding: why it happens, how it is fixed, whether that
    fix runs on its own, and how many are open / have been fixed (known_issues.py)."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"accountId": None, "kinds": [], "recent": []}
    _require_account_access(aid, op)

    def read():
        import known_issues
        path = _ledger_path(aid)
        if not os.path.isfile(path):
            return {"accountId": aid, "kinds": known_issues.summary_empty(), "recent": []}
        import parity_gate
        with cpdb.ro(path) as conn:
            out = {"accountId": aid, **known_issues.summary(conn)}
        accepted = parity_gate.accepted_kinds((accounts_auth.get_tenant_config(aid, "source") or {}).get("domain") or "")
        for k in out.get("kinds") or []:
            if k.get("id") in accepted:
                k["accepted"] = accepted[k["id"]]       # the operator's word: counted as matching by the gate
        return out
    return await _off_loop(read)


@app.get("/api/v2/known-issues/{issue_id}/users")
async def known_issue_users(issue_id: str, account_id: int | None = None, op: Operator = Depends(operator)):
    """The users one kind of finding affects in this account: open and fixed counts."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"issue": issue_id, "users": []}
    _require_account_access(aid, op)

    def read():
        import known_issues
        path = _ledger_path(aid)
        if not os.path.isfile(path):
            return {"issue": issue_id, "users": []}
        with cpdb.ro(path) as conn:
            return {"issue": issue_id, "users": known_issues.users_for(conn, issue_id)}
    return await _off_loop(read)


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


@app.get("/api/v2/migration-checks")
async def migration_checks_view(account_id: int | None = None, offset: int = Query(default=0, ge=0),
                                op: Operator = Depends(operator)):
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    _require_account_access(aid, op)
    return await _off_loop(_migration_checks_view, aid, offset)


def _dms_importing(account_id: int | None) -> bool:
    return any(j.get("job_name") == "dms" and j.get("account_id") == account_id and job_admission.is_live(j)
               for j in job_admission.list_active())


@app.post("/api/v2/one-to-one/run")
async def one_to_one_run(body: RunVerification, op: Operator = Depends(operator)):
    """Compare both tenants, then repair supported target differences per finished user.
    Runs as a job of its own (`verify`), including repairs and rechecks, under admission."""
    account_id = _resolve_account(body, op)
    limit = body.limit
    if limit is None:
        from config import Settings
        limit = Settings(account_id=account_id).verify_sample_per_service
    argv = [PY, "verify_sample.py"] + _account_argv(account_id)
    if limit:
        argv += ["--limit", str(limit)]
    for u in body.users:
        argv += ["--user", u]
    if body.services:
        import verify_sample
        bad = [x for x in body.services if x not in verify_sample.ALL_SERVICES]
        if bad:
            raise HTTPException(400, f"unknown service(s) {bad}; known: {list(verify_sample.ALL_SERVICES)}")
        argv += ["--services", ",".join(body.services)]
    target = ",".join(body.users) if body.users else "ALL"
    env = dict(os.environ, VERIFY_WORKERS="auto")
    if body.repair:
        argv += ["--repair-after-user"]
        if "repair" in body.model_fields_set:
            # Asked for by name (the page's "repair what it finds", a campaign's act): repair these users even while
            # automatic repair is paused. The pause stops the dispatcher and follow-ons, not a person's own request --
            # it left every campaign error act "found but not fixed" (VM, 28 Nov 2026).
            argv += ["--repair-requested"]

    def start():
        # A full check reads every mail while the DMS is still writing it: it would report the import as missing mail.
        if limit == 0 and _dms_importing(account_id):
            return False, ("A full one-to-one check is refused while the DMS is importing this account's mail: it would "
                           "read mail the import has not written yet. Wait for the DMS to finish, or run a sample.")
        return _run_admitted(argv, account_id, "verify", env=env)
    return await _gated(op, "one-to-one.run", body, target, start)


class RunTenantVerification(WriteAction):
    account_id: int | None = None


@app.get("/api/v2/one-to-one/tenant")
async def one_to_one_tenant(account_id: int | None = None, op: Operator = Depends(operator)):
    """The tenant's own one-to-one check, as last run (tenant_verify.py): users, groups,
    shared drives item by item, rooms, and the per-user verdicts. None until it has run."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"report": None}
    _require_account_access(aid, op)
    import tenant_verify
    return {"report": await _off_loop(tenant_verify.latest, aid)}


@app.post("/api/v2/one-to-one/tenant/run")
async def one_to_one_tenant_run(body: RunTenantVerification, op: Operator = Depends(operator)):
    """Check the whole tenant one to one, now: reads both, writes nothing to either. A job of
    its own (`verify-tenant`), so it shows on the Jobs page with its log."""
    account_id = _resolve_account(body, op)
    argv = [PY, "tenant_verify.py"] + _account_argv(account_id)
    return await _gated(op, "one-to-one.tenant", body, "TENANT",
                        lambda: _run_admitted(argv, account_id, "verify-tenant"))


def _tally_view(account_id: int | None) -> dict:
    """Every user's last per-user tally, from that account's own ledger, through a true
    read-only connection -- same shape and same reasoning as _verification_view just
    above, for tally.tally_user_and_save/db.user_tally instead of verify_sample's
    user_verification. NOT the whole-tenant fidelity number ("Run tally" on the reports
    panel); this is per user, and a user nobody has tallied yet is NOT_TALLIED, never a
    blank."""
    from config import Settings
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


@app.get("/api/v2/tally")
async def tally_status(account_id: int | None = None, op: Operator = Depends(operator)):
    """What the per-user tally last found for each user of this account. It runs on its
    own as each user finishes; see main.migrate_user and tally.tally_user_and_save."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"accountId": None, "users": [], "totals": {}, "onComplete": True}
    _require_account_access(aid, op)
    return await _off_loop(_tally_view, aid)


@app.get("/api/v2/dms/per-user")
async def dms_per_user(account_id: int | None = None, op: Operator = Depends(operator)):
    """Each mailbox's message count on the target against the source, for a bar per user while the DMS
    imports. Read-only on both tenants; counted at most once a minute (dms_progress.FRESH_SEC)."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"at": None, "users": []}
    _require_account_access(aid, op)

    def _read() -> dict:
        import dms_progress
        from auth import AuthManager
        from config import Settings
        from db import MigrationDB

        def pairs():
            db = MigrationDB(Settings(account_id=aid).db_path)
            try:
                return [(r["source_email"], r["target_email"], r["status"]) for r in db.all_identities()
                        if r["entity_type"] == "user" and r["target_email"]]
            finally:
                db.close()
        return dms_progress.view(aid, lambda: AuthManager(Settings(account_id=aid)), pairs)
    return await _off_loop(_read)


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


@app.post("/api/v2/dms/start")
async def dms_start(body: DmsStart, op: Operator = Depends(operator)):
    """Run the DMS pipeline again for this migration -- the same job the automatic follow-on starts
    (dms_pipeline: decide who is ready, import as a delta on the existing map, reconcile, align labels),
    followed by the verify with repair and the parity gate. For a cutover's final mail and for a run whose
    DMS was stopped. Refused while one is already running (job admission)."""
    account_id = _resolve_account(body, op)
    import oversight
    for side in ("target", "source"):      # the import reads the source and writes the target
        why = oversight.tenant_not_ready(account_id, side)
        if why:
            raise HTTPException(409, why)
    return await _gated(op, "dms.start", body, f"account:{account_id}",
                        lambda: _start_dms(account_id, require_clean=False, fresh=body.fresh_import,
                                           check_only=body.check_only, link_mail_later=body.link_mail_later,
                                           only_users=[u.strip() for u in body.only_users if u.strip()],
                                           why=f"started by {op.name}: {body.reason}"))


@app.post("/api/v2/tally/run")
async def tally_run(body: RunVerification, op: Operator = Depends(operator)):
    """Count both tenants for the chosen users (or every user). Use `repair=False`
    to count without scheduling autofix. Runs as a job named `user-tally` so it
    never shares a slot or a log file with the whole-tenant `main.py tally` behind "Run
    tally" on the reports panel; the two can run independently and neither's output lands
    in the other's log. `limit` from RunVerification is unused here (a tally is exhaustive,
    not sampled) and accepted only so the two share one request shape."""
    account_id = _resolve_account(body, op)
    users = [u.strip() for u in body.users]
    if any(not u or "," in u for u in users):
        raise HTTPException(400, "each selected user must be a single non-blank address")
    argv = [PY, "tally.py"] + _account_argv(account_id)
    for u in users:
        argv += ["--user", u]
    target = ",".join(users) if users else "ALL"
    then = _tally_follow("tally_fix", users) if body.repair else None
    return await _gated(op, "tally.run", body, target,
                        lambda: _run_admitted(argv, account_id, "user-tally", then=then))


# -- Server-side copy safety test (copy_safety.py) ---------------------------------
class CopySafetyStart(WriteAction):
    account_id: int | None = None
    user: str = Field(min_length=3)
    per_type: int = Field(default=2, ge=1, le=10)
    settle_min: float = Field(default=10, ge=0, le=120)


@app.post("/api/v2/copy-safety/start")
async def copy_safety_start(body: CopySafetyStart, op: Operator = Depends(operator)):
    """Does a server-side copy by this source user change anything on the source? An admitted
    job named `copy-safety`; it refuses a government source itself, and again here."""
    account_id = _resolve_account(body, op)

    def _start() -> tuple[bool, str]:
        import copy_safety
        from config import Settings
        why = copy_safety.refuse_reason(Settings(account_id=account_id), body.user)
        if why:
            return False, why
        argv = [PY, "copy_safety.py", "--account", str(account_id), "--user", body.user,
                "--per-type", str(body.per_type), "--settle-min", str(body.settle_min), "--apply"]
        return _run_admitted(argv, account_id, "copy-safety")
    return await _gated(op, "copy_safety.start", body, body.user, _start)


@app.get("/api/v2/copy-safety/latest")
async def copy_safety_latest(account_id: int | None = None, op: Operator = Depends(operator)):
    """The newest copy-safety report of this account, or null."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    _require_account_access(aid, op)

    def _read():
        import glob
        import json as _json
        found = sorted(glob.glob(os.path.join(HERE, "logs", str(aid), "copy-safety-*.json")))
        if not found:
            return None
        with open(found[-1]) as fh:
            return {**_json.load(fh), "file": os.path.basename(found[-1])}
    return await _off_loop(_read)


# -- Move route probe (move_probe.py) ---------------------------------------------------
class MoveProbeStart(WriteAction):
    account_id: int | None = None


@app.post("/api/v2/move-probe/run")
async def move_probe_run(body: MoveProbeStart, op: Operator = Depends(operator)):
    """Try moving a one-byte file between the two tenants through a shared drive, by each route a
    move could use (move_probe.py). An admitted job named `move-probe`; it writes to the source
    only when that is a declared sandbox, and says so when it is not."""
    account_id = _resolve_account(body, op)
    argv = [PY, "move_probe.py"] + _account_argv(account_id)
    return await _gated(op, "move_probe.run", body, "move-probe",
                        lambda: _run_admitted(argv, account_id, "move-probe"))


@app.get("/api/v2/move-probe")
async def move_probe_latest(account_id: int | None = None, op: Operator = Depends(operator)):
    """What the last probe of THIS pair found, per route, and whether a move run may be offered:
    only a direct pass, the one route the engine moves by."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    _require_account_access(aid, op)

    def _read():
        import move_probe
        from config import Settings
        from db import MigrationDB
        st = Settings(account_id=aid)
        path = _ledger_path(aid)
        results = move_probe.latest(MigrationDB(path), st) if os.path.isfile(path) else []
        by = {r["route"]: r for r in results}
        return {"accountId": aid, "pair": move_probe.pair_key(st), "results": results,
                "moveAvailable": bool((by.get("direct") or {}).get("ok")),
                "otherRouteOnly": bool((by.get("source-drive") or {}).get("ok")
                                       and not (by.get("direct") or {}).get("ok"))}
    return await _off_loop(_read)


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
    from config import Settings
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


@app.get("/api/v2/mirror")
async def mirror_status(account_id: int | None = None, op: Operator = Depends(operator)):
    """The pair's mirror: its settings, last cycles, lag, held deletions and conflicts."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"accountId": None}
    _require_account_access(aid, op)
    return await _off_loop(_mirror_view, aid)


@app.get("/api/v2/mirror/migrations")
async def mirror_migrations(account_id: int | None = None, op: Operator = Depends(operator)):
    """The migrations a mirror can follow: this account's launches that started,
    newest first, each with the users it chose (none = the whole tenant)."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    _require_account_access(aid, op)

    def _read() -> list[dict]:
        with cpdb.ro() as conn:
            rows = conn.execute(
                "SELECT id, started_at, reason, params_json FROM operator_actions_log "
                "WHERE action='migrate.start' AND outcome='OK' AND account_id IS ? "
                "ORDER BY started_at DESC LIMIT 30", (aid,)).fetchall()
        out = []
        for r in rows:
            try:
                p = json.loads(r["params_json"] or "{}")
            except ValueError:
                p = {}
            if p.get("dry_run"):
                continue
            out.append({"id": r["id"], "startedAt": r["started_at"], "reason": r["reason"],
                        "users": p.get("users") or []})
        return out
    return {"accountId": aid, "migrations": await _off_loop(_read)}


@app.put("/api/v2/mirror/settings")
async def mirror_settings(body: MirrorSettingsBody, op: Operator = Depends(operator)):
    """On/off, interval (at least 5 minutes), deletion mode and cap."""
    import mirror_scheduler as ms
    account_id = _resolve_account(body, op)

    def go() -> tuple[bool, str]:
        try:
            import background_delta as bg
            prior = bg.config(account_id)
            background = body.background if body.background is not None else prior.get('background', False)
            follow = body.follow_domains if body.follow_domains is not None else prior.get('follow_domains', False)
            recovery = {"source": body.source_recovery_admins if body.source_recovery_admins is not None else prior.get('recovery_admins', {}).get('source', []),
                        "target": body.target_recovery_admins if body.target_recovery_admins is not None else prior.get('recovery_admins', {}).get('target', [])}
            for candidates in recovery.values():
                if any(e.count('@') != 1 or not all(e.split('@')) or any(ch.isspace() for ch in e) for e in candidates):
                    raise ValueError("Recovery administrators must be complete email addresses")
            if follow and not background:
                raise ValueError("Domain follow-up requires background mode")
            if follow:
                from config import Settings
                import tenant_follow
                tenant_follow.arm(Settings(account_id=account_id), body.users, recovery)
            with cpdb.rw() as c:
                c.execute("INSERT INTO background_deltas(account_id,background,follow_domains,recovery_admins,state,updated_at) VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(account_id) DO UPDATE SET background=excluded.background,follow_domains=excluded.follow_domains,recovery_admins=excluded.recovery_admins,state=excluded.state,quiet_since=NULL,completed_at=NULL,updated_at=excluded.updated_at",
                    (account_id, int(background), int(follow), json.dumps(recovery),
                     'FOLLOWING' if background and body.enabled else 'OFF', bg.now()))
            saved = ms.save_settings(account_id, enabled=body.enabled, interval_min=body.interval_min,
                                     deletion_mode=body.deletion_mode, cap_pct=body.cap_pct, by=op.name,
                                     users=body.users)
        except (ValueError, OSError) as exc:
            return False, str(exc)
        return True, ("mirror on, every %d min" % saved["interval_min"]) if saved["enabled"] else "mirror off"
    return await _gated(op, "mirror.settings", body, str(account_id), go)


@app.post("/api/v2/mirror/run")
async def mirror_run(body: MirrorAccount, op: Operator = Depends(operator)):
    """One cycle now, as the job "mirror" -- queued behind other jobs like any other."""
    account_id = _resolve_account(body, op)
    return await _gated(op, "mirror.run", body, str(account_id), lambda: _start_mirror(account_id))


@app.post("/api/v2/mirror/deletions")
async def mirror_deletions(body: MirrorDecision, op: Operator = Depends(operator)):
    """A person's answer to deletions a cycle held: apply them (each to the target's bin)
    or keep them. Runs as the job "mirror", so it never lands mid-cycle; the pair's
    deletions resume afterwards either way."""
    account_id = _resolve_account(body, op)
    return await _gated(op, f"mirror.deletions.{body.decision}", body, str(account_id),
                        lambda: _start_mirror(account_id, decide=body.decision))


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


@app.get("/api/v2/runs/{account_id}/phases")
async def run_phases_view(account_id: int, op: Operator = Depends(operator)):
    """The latest migrate run's record: its phases in order, each PENDING / RUNNING / DONE /
    STOPPED / FAILED with times, and where a start now would resume (`resumeFrom`)."""
    require_login(op)
    _require_account_access(account_id, op)

    def read():
        import run_phases
        path = _ledger_path(account_id)
        if not os.path.isfile(path):
            return {"accountId": account_id, "record": None}
        try:
            with cpdb.ro(path) as conn:
                left = conn.execute("SELECT COUNT(*) FROM identity_map WHERE entity_type='user' AND status<>'DONE'").fetchone()[0]
                users = conn.execute("SELECT COUNT(*) FROM identity_map WHERE entity_type='user'").fetchone()[0]
                # A failed or stopped record is history once every account has finished in a later pass: the card says so
                # instead of showing red "failed" chips over a finished migration (a. -> b., 13 Dec 2026).
                return {"accountId": account_id, "record": run_phases.latest(conn), "allUsersDone": bool(users) and not left}
        except sqlite3.OperationalError:      # a ledger from before run_phases
            return {"accountId": account_id, "record": None}
    return await _off_loop(read)


@app.get("/api/v2/history")
async def history(account_id: int | None = None, op: Operator = Depends(operator)):
    """Every run this account has ever had, newest first -- migrate, delta, seed,
    reset, wipe, full-setup, verify, tally, dms, trim-filler, repair. See
    _history_view for where each of those comes from."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"accountId": None, "runs": []}
    _require_account_access(aid, op)
    return await _off_loop(_history_view, aid)


@app.get("/api/v2/quick/latest")
async def quick_latest(account_id: int | None = None, op: Operator = Depends(operator)):
    """The newest one-to-one verification a quick migration saved for this account,
    or null. Written by the run itself on the server, so it is here whether or not
    anyone was watching when it finished."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"report": None}
    _require_account_access(aid, op)
    import verify_sample

    def _this_pair():
        # A previous pair's quick check is not this pair's (it read "seeduser122" under
        # gorkhatweed.com -> s.sarafgloabalexim.com).
        from config import Settings
        rep = verify_sample.latest(aid)
        st = Settings(account_id=aid)
        pair = ((st.source_domain or "").lower(), (st.target_domain or "").lower())
        if rep and all(pair) and ((rep.get("sourceDomain") or "").lower(),
                                  (rep.get("targetDomain") or "").lower()) != pair:
            return None
        return rep
    return {"report": await _off_loop(_this_pair)}


@app.get("/api/v2/quick/latest.md")
async def quick_latest_markdown(account_id: int | None = None, op: Operator = Depends(operator)):
    """The same verification as a document to read or hand to Claude Code."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        raise HTTPException(404, "no account in context")
    _require_account_access(aid, op)
    import verify_sample
    path = os.path.join(verify_sample.quick_dir(aid), "latest.md")
    if not os.path.isfile(path):
        raise HTTPException(404, "no quick migration has been verified yet")
    return FileResponse(path, media_type="text/markdown", filename=f"quick-verification-{aid}.md",
                        content_disposition_type="attachment")


class ScheduleMigration(StartMigration):
    # ISO time with an offset or Z ("2026-11-03T02:00:00+05:45"); never a bare local time.
    run_at: str


@app.post("/api/v2/migrate/schedule")
async def schedule_add(body: ScheduleMigration, op: Operator = Depends(operator)):
    """Start a migration at a chosen hour. Stores the body the Start dialog would have sent;
    the loop below sends it through migrate_start when the time comes, so every gate, audit
    row and queue rule applies then, not now."""
    require_admin(op)
    account_id = _resolve_account(body, op)
    try:
        when = scheduled_runs.to_utc_iso(body.run_at)
    except ValueError as exc:
        raise HTTPException(400, f"run_at: {exc}") from exc
    if when <= scheduled_runs.now_iso(60):
        raise HTTPException(400, "run_at must be at least a minute from now")
    payload = body.model_dump(exclude={"run_at"})
    payload["account_id"] = account_id
    run_id = await _off_loop(scheduled_runs.add, account_id, when, payload, op.name)
    return {"id": run_id, "runAt": when}


@app.get("/api/v2/migrate/schedule")
async def schedule_list(account_id: int | None = None, op: Operator = Depends(operator)):
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    _require_account_access(aid, op)
    return {"runs": await _off_loop(scheduled_runs.listing, aid)}


@app.delete("/api/v2/migrate/schedule/{run_id}")
async def schedule_cancel(run_id: int, account_id: int | None = None, op: Operator = Depends(operator)):
    require_admin(op)
    aid = account_id if account_id is not None else op.account_id
    _require_account_access(aid, op)
    if not await _off_loop(scheduled_runs.cancel, run_id, aid):
        raise HTTPException(404, "no pending scheduled run with that id")
    return {"cancelled": run_id}


SCHEDULE_POLL_SEC = 30


async def _start_due_runs() -> None:
    due, missed = await _off_loop(scheduled_runs.claim_due)
    if missed:
        log.warning("scheduled runs: %d missed their hour", missed)
    for run in due:
        # The operator who scheduled it, as far as the audit trail goes; the account is the one
        # it was scheduled for, so migrate_start's own account check passes.
        op = Operator(name=f"scheduled by {run['requestedBy']}", role="admin",
                      account_id=run["accountId"], login_id=run["accountId"], is_superadmin=True)
        try:
            body = StartMigration(**run["payload"])
            res = await migrate_start(body, op)
            await _off_loop(scheduled_runs.finish, run["id"], True, str(res)[:300])
        except HTTPException as exc:
            await _off_loop(scheduled_runs.finish, run["id"], False, f"{exc.status_code}: {exc.detail}")
        except Exception as exc:      # noqa: BLE001 - one bad run must not stop the next
            await _off_loop(scheduled_runs.finish, run["id"], False, repr(exc))


async def _scheduled_runs_loop() -> None:
    while True:
        try:
            await asyncio.sleep(SCHEDULE_POLL_SEC)
            await _start_due_runs()
        except asyncio.CancelledError:
            raise
        except Exception as exc:      # noqa: BLE001 - the loop must outlive a bad pass
            log.warning("scheduled-run sweep failed: %r", exc)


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


@app.get("/api/v2/whatsapp/webhook")
async def whatsapp_verify(request: Request):
    q, env = request.query_params, _whatsapp_env()
    token = env.get("WHATSAPP_VERIFY_TOKEN", "")
    if q.get("hub.mode") == "subscribe" and token and hmac.compare_digest(q.get("hub.verify_token", ""), token):
        return Response(q.get("hub.challenge", ""), media_type="text/plain")
    raise HTTPException(403, "verification failed")


@app.post("/api/v2/whatsapp/webhook")
async def whatsapp_inbound(request: Request):
    import client_update
    body = await request.body()
    if not client_update.verify_signature(body, request.headers.get("x-hub-signature-256"),
                                          _whatsapp_env().get("WHATSAPP_APP_SECRET", "")):
        raise HTTPException(403, "bad signature")
    try:
        wanted = client_update.asked(json.loads(body or b"{}"))
    except ValueError:
        wanted = []
    for account_id, number in wanted:
        def reply(a=account_id, n=number):
            try:
                log.info("whatsapp STATUS for account %s: %s", a, client_update.answer(a, n))
            except Exception as exc:      # noqa: BLE001 - Meta only needs the 200; the failure is logged
                log.warning("whatsapp STATUS for account %s failed: %s", a, exc)
        threading.Thread(target=reply, daemon=True, name=f"whatsapp-{account_id}").start()
    return {"ok": True}


# --- Adminless source: each user signs in once (user_signin.py) -------------------------------------------------
# The two sign-in routes are the only public ones here: they carry no session, start Google's own sign-in, and keep a
# token only for an address of the account's source domain that allowed every permission (user_signin.finish).
import urllib.parse
from config import Settings

_SIGNIN_PENDING: dict[str, tuple[int, str]] = {}   # ponytail: in-process; a sign-in begun before an API restart is opened again


def _signin_page(title: str, body: str, code: int = 200):
    from fastapi.responses import HTMLResponse
    import user_signin
    return HTMLResponse(user_signin._page(title, body).decode(), status_code=code,
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def _local_host(url_or_host: str) -> bool:
    host = urllib.parse.urlsplit(url_or_host if "//" in url_or_host else "//" + url_or_host).hostname or ""
    return host in ("localhost", "127.0.0.1", "::1")


@app.get("/api/v2/signin")
async def user_signin_start(request: Request, account: int, u: str = ""):
    """The link each source user opens: straight on to Google's sign-in for this migration's sign-in app."""
    from fastapi.responses import RedirectResponse
    import user_signin

    def work():
        s = Settings(account_id=account)
        if s.source_auth != "user":
            return None
        cfg = user_signin._client(s)
        redirect = user_signin._redirect(cfg)
        if _local_host(redirect) and not _local_host(request.headers.get("host", "")):
            # Google would send this person back to localhost -- their own computer -- and the sign-in would be lost
            # (adminless test, 15 Dec 2026). Say so before they sign in, not after.
            return "local"
        return user_signin.start(s, cfg, redirect, u)
    try:
        got = await _off_loop(work)
    except Exception:          # noqa: BLE001 - no account, no app: the same plain answer
        got = None
    if got == "local":
        return _signin_page("Not ready yet", "This sign-in link is not set up for use from other computers yet. "
                            "Ask whoever sent it to finish setting it up, then open it again.", 409)
    if not got:
        return _signin_page("Link not active", "This sign-in link is not active. Ask whoever sent it for a new one.", 404)
    url, state, verifier = got
    if len(_SIGNIN_PENDING) > 5000:
        _SIGNIN_PENDING.clear()
    _SIGNIN_PENDING[state] = (account, verifier)
    return RedirectResponse(url, status_code=302)


@app.get("/api/v2/signin/callback")
@app.get("/oauth/user-callback")
async def user_signin_callback(state: str = "", code: str = "", error: str = ""):
    import html as _html
    import user_signin
    got = _SIGNIN_PENDING.pop(state, None)
    if error:
        return _signin_page("Not connected", "You did not allow access, so nothing was connected. "
                            "Open your link again whenever you are ready.")
    if not got or not code:
        return _signin_page("Link expired", "Open your link again.", 400)
    account, verifier = got

    def work():
        s = Settings(account_id=account)
        cfg = user_signin._client(s)
        return user_signin.finish(s, cfg, user_signin._redirect(cfg), code, verifier)
    try:
        who = await _off_loop(work)
    except Exception as exc:          # noqa: BLE001 - said to the person, plainly
        return _signin_page("Not connected", _html.escape(str(exc)[:300]), 400)
    log.info("adminless sign-in: account %s, %s", account, who)
    return _signin_page("Done, thank you", f"{_html.escape(who)} is connected. "
                        "You can close this page; nothing else is needed from you.")


def _signin_origin(s) -> str:
    import user_signin
    return os.getenv("BITPORT_SIGNIN_ORIGIN", "").rstrip("/") or user_signin._redirect(
        user_signin._client(s)).split("/api/v2/", 1)[0].split("/oauth/", 1)[0]


@app.get("/api/v2/signins")
async def adminless_signins(account_id: int | None = None, check: bool = False, op: Operator = Depends(operator)):
    """For the operator: whether this migration's source is adminless, the link to send, and who has signed in.
    `check` also asks Google whether each kept sign-in still works (a person can withdraw it)."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    _require_account_access(aid, op)

    def work():
        import user_signin
        s = Settings(account_id=aid)
        if s.source_auth != "user":
            return {"adminless": False}
        base = f"{_signin_origin(s)}/api/v2/signin?account={aid}"
        rows = user_signin.people(s)
        if check:
            works = {r["user"]: r["token"] for r in user_signin.status(s)}
            for r in rows:
                r["token"] = works.get(r["user"])
        for r in rows:
            r["link"] = f"{base}&u={urllib.parse.quote(r['user'])}"
        public = os.getenv("BITPORT_SIGNIN_ORIGIN", "").rstrip("/")
        local = _local_host(user_signin._redirect(user_signin._client(s)))
        return {"adminless": True, "link": base, "domain": s.source_domain, "people": rows,
                "signedIn": sum(r["signedIn"] for r in rows),
                # The sign-in app sends people back to localhost: only this computer can sign in. The fix is one return
                # address added to the app in the source org's Google Cloud console.
                "localOnly": local, "addRedirect": f"{public}/api/v2/signin/callback" if (local and public) else ""}
    return await _off_loop(work)


@app.put("/api/v2/signins/client")
async def adminless_client(body: dict, account_id: int | None = None, op: Operator = Depends(operator)):
    """Make this migration adminless: keep the source organisation's own sign-in app (the OAuth client JSON from its
    Google Cloud project), mode 0600 beside the account's keys. Refused while a job runs for the account."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    _require_account_access(aid, op)
    import user_signin
    why = user_signin.check_client(body)
    if why:
        raise HTTPException(400, why)

    def work():
        import job_admission
        if any(r.get("account_id") == aid for r in job_admission.list_active()):
            raise HTTPException(409, "a job is running for this migration; upload the sign-in app when it is idle")
        s = Settings(account_id=aid)
        keys = os.path.dirname(s.target_sa_key or "")
        if not keys or not os.path.isdir(keys):
            raise HTTPException(409, "set up the target first: its keys folder does not exist yet")
        path = os.path.join(keys, user_signin.CLIENT_FILE)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(body, fh)
        return {"ok": True, "link": f"{_signin_origin(Settings(account_id=aid))}/api/v2/signin?account={aid}"}
    return await _off_loop(work)


@app.get("/api/v2/status")
async def migration_status(account_id: int | None = None, op: Operator = Depends(operator)):
    """Where this migration stands, in plain words (status_view.py). Anyone who may see the migration gets the progress; a
    superadmin also gets `internal` -- running jobs, the daily-limit schedule and open incidents -- which says HOW the work is
    done and is never sent to a client."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    _require_account_access(aid, op)
    path = _account_db_path(aid)
    if not path or not os.path.isfile(path):
        raise HTTPException(404, "this migration has no ledger yet")

    def work() -> dict:
        import cap_schedule
        import lifecycle
        import run_watch
        import status_view
        from db import MigrationDB

        def domain(side: str) -> str:
            return (accounts_auth.get_tenant_config(aid, side) or {}).get("domain") or ""
        import parity_gate
        try:
            gate = json.loads((parity_gate.HERE / "logs" / "reports" / str(aid) / "parity-gate-latest.json").read_text())
        except (OSError, ValueError):
            gate = None          # never gated: the page keeps its spot-check stage
        d = MigrationDB(path)
        try:
            out = status_view.build(d, runs=run_watch.list_runs(aid, limit=60),
                                    approved_at=lifecycle.state(aid).get("approved_at"),
                                    domains=(domain("source"), domain("target")), gate=gate)
            if op.is_superadmin:
                out["internal"] = {
                    "jobs": [{"name": j.get("job_name"), "pid": j.get("pid"), "startedAt": j.get("started_at")}
                             for j in _account_jobs(aid)],
                    "capSchedule": cap_schedule.view(d),
                    "incidents": [{"id": i.get("id"), "kind": i.get("kind"), "title": i.get("title"),
                                   "severity": i.get("severity"), "status": i.get("status")}
                                  for st in ("open", "acknowledged")
                                  for i in run_watch.list_incidents(st, account_id=aid, limit=20)]}
            return out
        finally:
            d.close()
    return await _off_loop(work)


class CapScheduleAction(WriteAction):
    account_id: int | None = None
    action: Literal["plan", "pause", "resume", "clear"]
    daily_gb: float | None = Field(default=None, gt=0, le=5000)
    users: list[str] = []                  # plan: default = every user not DONE
    user_workers: int | None = Field(default=None, ge=1, le=64)
    drive_file_workers: int | None = Field(default=None, ge=1, le=16)
    wait_for_window: bool = True           # plan: if the last 24 h already used the allowance, start when it is back
    sleep_services: list[Literal["contacts", "tasks", "link_rewrite"]] = []     # plan: work for finished users while Drive sleeps at the limit


@app.get("/api/v2/cap-schedule")
async def cap_schedule_view(account_id: int | None = None, op: Operator = Depends(operator)):
    """The daily-limit schedule of one account: its batches, whether it sleeps or is paused, and what the last 24 h
    already copied."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    _require_account_access(aid, op)
    import cap_schedule
    from db import MigrationDB
    path = _account_db_path(aid)
    if not path or not os.path.isfile(path):
        return {"batches": [], "paused": False, "wakeAt": None, "completeAt": None, "options": {}}
    d = MigrationDB(path)
    try:
        return await _off_loop(cap_schedule.view, d)
    finally:
        d.close()


@app.post("/api/v2/cap-schedule")
async def cap_schedule_run(body: CapScheduleAction, op: Operator = Depends(operator)):
    """Make, pause, resume or clear the plan. `plan` cuts the users still not DONE into batches sized to the daily
    budget (largest first, from the source scan) and replaces every batch not yet started."""
    aid = _resolve_account(body, op)

    def _go() -> tuple[bool, str]:
        import cap_schedule
        from datetime import datetime, timezone
        from db import MigrationDB
        path = _account_db_path(aid)
        if not path or not os.path.isfile(path):
            return False, "this account has no ledger yet"
        d = MigrationDB(path)
        try:
            cap_schedule.ensure_tables(d)
            if body.action == "pause" or body.action == "resume":
                cap_schedule.set_paused(d, body.action == "pause")
                return True, "the schedule is paused" if body.action == "pause" else "the schedule is running"
            if body.action == "clear":
                return True, f"{cap_schedule.clear(d)} batch(es) not yet started were removed"
            users = body.users or cap_schedule.pending_users(d)
            if not users:
                return False, "every user is DONE: nothing to plan"
            budget = int((body.daily_gb or cap_schedule.DEFAULT_DAILY_GB) * 1024 ** 3)
            sizes, scanned = cap_schedule.user_sizes(d, users)
            batches = cap_schedule.plan_batches(sizes, budget)
            cap_schedule.save_plan(d, batches, sizes, {"user_workers": body.user_workers,
                                                       "drive_file_workers": body.drive_file_workers,
                                                       "sleep_services": body.sleep_services})
            now = datetime.now(timezone.utc)
            waits = ""
            if body.wait_for_window and cap_schedule.copied_bytes_24h(d, now) >= 0.9 * budget:
                wake = cap_schedule.wake_time(cap_schedule.copies_in_window(d, now), now)
                cap_schedule.set_first_wake(d, wake)
                waits = f"; the last 24 h already used the allowance, so the first batch starts {cap_schedule.iso(wake)}"
            cap_schedule.set_paused(d, False)
            return True, (f"{len(batches)} batch(es) for {len(users)} users, {scanned} sized by the source scan"
                          f" (budget {budget / 1024 ** 3:.0f} GB a day){waits}")
        finally:
            d.close()
    return await _gated(op, f"cap_schedule.{body.action}", body, f"account:{aid}", _go)


class StartFinalChecks(WriteAction):
    account_id: int | None = None


@app.post("/api/v2/final-checks")
async def final_checks_start(body: StartFinalChecks, op: Operator = Depends(operator)):
    """The checks after a migration as one resumable workflow (final_checks.py): Delta, Google's import catch-up, held
    link mail cleared, full one-to-one check, duplicate purge, tally, gate, re-check, gate again. It is not a job itself:
    each step's job takes this account's slot as the API would, and a second start while it runs is refused. Started
    again after it stopped, it resumes at the first step not done."""
    account_id = _resolve_account(body, op)

    def go():
        import final_checks
        from config import Settings
        db_path = Settings(account_id=account_id).db_path
        pid = final_checks.running(db_path)
        if pid:
            return False, f"the final checks are already running (pid {pid})"
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        log = os.path.join(HERE, "logs", "jobs", str(account_id), "runs", f"final-checks.{stamp}.log")
        os.makedirs(os.path.dirname(log), exist_ok=True)
        with open(log, "a") as out:
            p = subprocess.Popen([PY, "final_checks.py", "--account-id", str(account_id)], cwd=HERE,
                                 env={**os.environ, "MIGRATION_DB": db_path}, stdout=out, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
        return True, f"final checks started pid {p.pid}; they resume where they stopped if started again"
    return await _gated(op, "final-checks.start", body, str(account_id), go)


@app.post("/api/v2/migrate/delta")
async def migrate_delta(body: StartDelta, op: Operator = Depends(operator)):
    """Run the catch-up pass.

    Goes through job_admission like migrate does -- it is the same engine
    against the same tenant, so it consumes the same memory and must count
    against the same cap. Treating it as "lighter" because it usually moves
    less would let it run alongside a full migration and halve both.
    """
    # The migration being looked at, not the operator's own account. Built
    # from op.account_id, the button on account 7's page ran a delta for
    # whoever was signed in: a superadmin pressing it created and migrated
    # into an empty account of their own, reported success, and left the
    # migration on screen untouched. Authorised the same way repair is.
    account_id = _resolve_account(body, op)

    from config import Settings
    mode = body.mail_mode or ("split" if "gmail" in _expand_all(body.services) else "engine")
    services, env, ordered = _mail_plan(body.services, mode, Settings(account_id=account_id).rewrite_drive_links)
    argv = ([PY, "main.py"] + _account_argv(account_id)
            + ["delta", "--services", ",".join(services),
               "--days", str(body.days)])
    if ordered:
        argv.append("--ordered")
    for u in body.users:
        argv += ["--user", u]
    target = ",".join(body.users) if body.users else "ALL"
    return await _gated(op, "migrate.delta", body, target,
                        lambda: _run_admitted(argv, account_id, "delta", env=env))


@app.post("/api/v2/seed/trim-filler")
async def seed_trim_filler(body: TrimFillerRequest, op: Operator = Depends(operator)):
    """Delete filler from accounts that are over their share of the pool.

    The same gates as a seed -- typed domain, sandbox declaration, seeding
    enabled on the account -- because it is a delete. It PREVIEWS unless
    `apply` is set: the job reports what it would remove and removes nothing.
    Launched from here rather than webui.py so it can run beside a fill
    without restarting the process that owns it.
    """
    account_id = _resolve_account(body, op)

    def _go() -> tuple[bool, str]:
        import webui
        if not webui._seed_ok(account_id):
            return False, "seeding is not enabled on this account"
        argv, env, err = webui.seed_argv(
            {"confirm_domain": body.confirm_domain, "trim_filler": True,
             "trim_apply": body.apply, "users": body.users}, account_id)
        if err:
            return False, err
        # _start_admitted runs from the repo root; the seeder lives beside its
        # own modules.
        argv[1] = os.path.join(HERE, "data-generator", argv[1])
        return _run_admitted(argv, account_id, "trim-filler", env=env)
    return await _gated(op, "seed.trim_filler." + ("apply" if body.apply else "preview"), body,
                        body.confirm_domain, _go)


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


@app.get("/api/v2/seed/trim-filler/status")
async def seed_trim_filler_status(account_id: int | None = None, op: Operator = Depends(operator)):
    """How the last trim (preview or delete) went, and whether one is running."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    if not aid:
        return {"hasRun": False, "running": False, "mode": None, "done": 0, "total": 0,
                "affected": [], "summary": None, "lines": []}
    _require_account_access(aid, op)
    return await _off_loop(_trim_status, aid)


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


@app.get("/api/v2/jobs/completed")
async def jobs_completed(op: Operator = Depends(operator)):
    """Finished runs. A superadmin sees every account's -- they watch other
    accounts' jobs run, and what those jobs did must not vanish from the same
    page when they end. Anyone else sees their own account's."""
    require_login(op)
    if op.is_superadmin:
        return {"jobs": await _off_loop(_completed_across, None)}
    return {"jobs": await _off_loop(_completed_across, [op.account_id] if op.account_id else [])}


@app.get("/api/v2/jobs/history")
async def jobs_history(run: str, account_id: int, op: Operator = Depends(operator)):
    """One archived run, with its transcript, for the account that ran it."""
    require_login(op)
    _require_account_access(account_id, op)

    def _load():
        import webui
        if run.startswith("repair-") and run[7:].isdigit():
            found = _repair_runs_as_jobs(account_id, int(run[7:]))
            return found[0] if found else None
        return webui.load_job_archive(account_id, run)     # validates `run` against its own pattern
    return {"result": await _off_loop(_load)}


@app.post("/api/v2/jobs/{pid}/stop")
async def job_stop(pid: int, body: JobSignal, op: Operator = Depends(operator)):
    # The second Stop forces whoever sends it: the first one is remembered on the
    # job's admission row, not in one page's memory -- a reload or another browser
    # used to send a second polite stop to a run that had ignored the first.
    force = body.force or await _off_loop(job_admission.stop_asked, pid)

    def _stop() -> tuple[bool, str]:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:      # it ended on its own: say so, not a 500 (a. -> b., 18 Nov 2026)
            return False, f"pid {pid} has already exited"
        if not force:
            # SIGINT, not SIGKILL: the engine handles it cooperatively, finishes
            # the item in flight and commits, so the ledger stays resumable.
            os.kill(pid, 2)
            job_admission.note_stop(pid)
            return True, f"SIGINT -> {pid}"
        # The second resort, for a run that took the interrupt and is still
        # going: the engine only looks at its stop flag between items, so one
        # file with a hundred slow grants keeps a "stopped" run alive for an
        # hour. Only a process this app runs is killable this way, because
        # unlike SIGINT this cannot be shrugged off and the pid is the
        # caller's word.
        import webui
        if pid not in {j["pid"] for j in webui._external_processes()}:
            return False, f"pid {pid} is not a migration job"
        os.kill(pid, 9)
        return True, f"SIGKILL -> {pid}" + ("" if body.force else " (second stop)")
    return await _gated(op, "job.force-stop" if force else "job.stop",
                        body, str(pid), _stop)


@app.post("/api/v2/retry")
async def retry_item(body: RetryItem, op: Operator = Depends(operator)):
    """
    Retry one item by clearing its FAILED audit row, then running a delta
    pass scoped to that user. Delta is used rather than migrate because
    migrate skips any user already marked DONE -- the exact trap that made a
    previous re-run silently no-op.
    """
    def _retry() -> tuple[bool, str]:
        # audit_log lives in the SHARED control-plane db only for the
        # legacy account (account_id is None or 1, where that has always
        # been the same file) -- a real SaaS account's own audit_log is in
        # its own data/accounts/{id}/migration.db, a different file
        # entirely. cpdb.rw() always points at the shared file, so it is
        # only correct here when there is no account to scope to.
        if op.account_id is None:
            with cpdb.rw() as conn:
                n = conn.execute(
                    "DELETE FROM audit_log WHERE source_user=? AND item_id=? "
                    "AND status LIKE 'FAILED%'",
                    (body.source_user, body.item_id)).rowcount
        else:
            from config import Settings

            db_path = Settings(account_id=op.account_id).db_path
            conn = sqlite3.connect(db_path, timeout=30.0)
            try:
                conn.execute("PRAGMA busy_timeout=30000")
                n = conn.execute(
                    "DELETE FROM audit_log WHERE source_user=? AND item_id=? "
                    "AND status LIKE 'FAILED%'",
                    (body.source_user, body.item_id)).rowcount
                conn.commit()
            finally:
                conn.close()
        argv = ([PY, "main.py"] + _account_argv(op.account_id)
                + ["delta", "--services", "drive", "--user", body.source_user])
        ok, detail = _spawn(argv)
        return ok, f"cleared {n} failed row(s); {detail}"
    return await _gated(op, "item.retry", body,
                        f"{body.source_user}:{body.item_id}", _retry)


@app.post("/api/v2/emergency/revert-public")
async def revert_public(body: RevertPublic, op: Operator = Depends(operator)):
    """
    The kill switch. Revokes every `anyone` grant on the chosen tenant.

    Typed confirmation on top of the Reason Code because this is the one
    action whose blast radius is every file in a tenant.
    """
    if body.confirm != "REVERT":
        raise HTTPException(400, "confirm must be the literal string REVERT")

    def _revert() -> tuple[bool, str]:
        script = os.path.join(HERE, "unpublish_target.py")
        if not os.path.isfile(script):
            return False, ("unpublish_target.py is not present on this node -- "
                           "cannot revert; run the ACL audit and clear by hand")
        return _spawn([PY, script, "--tenant", body.tenant, "--yes"])
    return await _gated(op, "acl.revert_public", body, body.tenant, _revert)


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


@app.post("/api/v2/provision/start")
async def provision_start(body: StartProvision, op: Operator = Depends(operator)):
    """
    Launch `main.py provision-users` detached, same as benchmark launches --
    it survives the request, and progress is read back from the log rather
    than held in this process's memory, so a restart does not lose it.
    """
    def _launch() -> tuple[bool, str]:
        argv = ([PY, "main.py"] + _account_argv(op.account_id)
                + ["provision-users", "--tenant", body.tenant, "--yes", "--launcher-admitted"])
        if body.dry_run:
            argv.append("--dry-run")
        return _run_admitted(argv, op.account_id, "provision-users")
    return await _gated(op, "provision.start", body, body.tenant, _launch)


@app.get("/api/v2/user-profiles")
async def user_profiles_status(account_id: int | None = None, op: Operator = Depends(operator)):
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    _require_account_access(aid, op)
    def read():
        from types import SimpleNamespace
        import user_profiles
        path = _ledger_path(aid)
        if not os.path.isfile(path):
            return []
        with cpdb.ro(path) as c:
            return user_profiles.latest(SimpleNamespace(conn=c))
    return {"profiles": await _off_loop(read)}


@app.get("/api/v2/user-profiles/export.csv")
async def user_profiles_csv(account_id: int | None = None, op: Operator = Depends(operator)):
    require_login(op)
    result = await user_profiles_status(account_id, op)
    import user_profiles
    from fastapi.responses import Response
    return Response(user_profiles.export_csv(result["profiles"]), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="user-profile-comparison.csv"'})


@app.post("/api/v2/user-profiles/start")
async def user_profiles_start(body: SyncUserProfiles, op: Operator = Depends(operator)):
    aid = _resolve_account(body, op)
    argv = [PY, "user_profiles.py"] + _account_argv(aid) + ["--launcher-admitted"]
    if not body.dry_run:
        argv.append("--apply")
    return await _gated(op, "user-profiles.sync", body, "TARGET_PROFILES",
        lambda: _run_admitted(argv, aid, "user-profiles"))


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


@app.get("/api/v2/provision/status")
async def provision_status(tenant: str = "target", op: Operator = Depends(operator)):
    """Running state + live progress, parsed from the log the launch wrote.

    Total is `identity_count()` -- the same denominator provision-users
    itself iterates -- not a guess, so "N of M" always means the same N/M
    the CLI would print.

    identity_count() itself still reads the SHARED control-plane db
    (cpdb.ro()) -- correct for the legacy account, an approximation for a
    real SaaS account until identity_count() also learns to take an
    account_id. Flagged here rather than silently shipped as exact: a
    provisioning progress bar reading the wrong denominator is confusing,
    not dangerous, and this endpoint already has no per-account identity
    table to read from yet.
    """
    require_reader(op)
    def _read() -> dict:
        log_path = _provision_log_path(tenant, op.account_id)
        ps = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True,
                            text=True).stdout
        pid = None
        needle = (f"--account-id {op.account_id}" if op.account_id is not None else None)
        for line in ps.splitlines():
            if ("provision-users" in line and f"--tenant {tenant}" in line
                    and "grep" not in line
                    and (needle is None or needle in line)):
                pid = int(line.strip().split(None, 1)[0])
                break
        if not os.path.isfile(log_path):
            return {"running": pid is not None, "pid": pid, "created": 0,
                    "failed": 0, "total": cpdb.identity_count(op.account_id), "tail": []}
        with open(log_path, encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
        starts = [i for i, line in enumerate(lines) if line.startswith("=== run started ")]
        if starts:
            lines = lines[starts[-1] + 1:]
        parsed = _parse_provision_log(lines)
        return {"running": pid is not None, "pid": pid,
                "created": parsed["created"], "existing": parsed["existing"],
                "failed": parsed["failed"], "users": parsed["users"],
                "total": cpdb.identity_count(op.account_id),
                # Redacted, not raw: provision.py prints each new account's
                # password once, and this response goes to a browser.
                "tail": [("        password: <hidden>"
                          if _PROVISION_SECRET_RE.search(ln) else ln.rstrip())
                         for ln in lines[-30:]]}
    return await _off_loop(_read)


@app.post("/api/v2/identities/auto-map")
async def identities_auto_map(body: BuildIdentityMap,
                              op: Operator = Depends(operator)):
    """Build identity_map by matching localparts across the two tenants.

    A UI front end for `main.py init-db --auto-map`, not a second
    implementation -- same reasoning as provision.start above. It runs
    detached and writes to a log the status endpoint reads, because
    listing both directories on a 200-account tenant takes longer than a
    request should hold.
    """
    require_login(op)
    # The account on screen, not the caller's own: a superadmin mapping another
    # account's pair mapped its OWN empty account instead.
    aid = _resolve_account(body, op)

    def _launch() -> tuple[bool, str]:
        log = _identity_map_log_path(aid)
        argv = ([PY, "main.py"] + _account_argv(aid)
                + ["init-db", "--auto-map"])
        if body.include_missing:
            argv.append("--include-missing")
        with open(log, "wb") as fh:
            proc = subprocess.Popen(argv, cwd=HERE, stdout=fh,
                                    stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL,
                                    start_new_session=True)
        threading.Thread(target=_discover_when_mapped, args=(proc, aid), daemon=True).start()
        return True, f"building the identity map, pid {proc.pid}; the source is indexed when it finishes"

    return await _gated(op, "identities.auto_map", body, "identity_map", _launch)


class ExperimentAction(WriteAction):
    account_id: int | None = None


_EXPERIMENT_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


def _experiment_dir(name: str) -> str:
    if not _EXPERIMENT_NAME.match(name or ""):
        raise HTTPException(400, "an experiment name is 1-40 lowercase letters, digits or dashes")
    return os.path.join(HERE, "logs", "experiments", name)


@app.post("/api/v2/experiments/{name}/start")
async def experiment_start(name: str, body: ExperimentAction, op: Operator = Depends(operator)):
    """Bookmark every log and the ledger now (run_digest.py start), so the digest built later reads
    only what this experiment wrote. Read-only on everything but its own folder."""
    _experiment_dir(name)
    aid = _resolve_account(body, op)

    def _launch() -> tuple[bool, str]:
        out = subprocess.run([PY, "run_digest.py", "start", "--account", str(aid), "--name", name],
                             cwd=HERE, capture_output=True, text=True, timeout=120)
        return out.returncode == 0, (out.stdout or out.stderr).strip()[-300:]
    return await _gated(op, "experiment.start", body, name, _launch)


@app.post("/api/v2/experiments/{name}/digest")
async def experiment_digest(name: str, body: ExperimentAction, op: Operator = Depends(operator)):
    """Fold what the experiment appended into digest.md/json, detached: reading a long run's logs
    takes longer than a request should hold, and it must not take the account's job slot."""
    d = _experiment_dir(name)
    aid = _resolve_account(body, op)
    if not os.path.isfile(os.path.join(d, "bookmark.json")):
        raise HTTPException(409, "bookmark this experiment first")

    def _launch() -> tuple[bool, str]:
        with open(os.path.join(d, "digest.log"), "wb") as fh:
            proc = subprocess.Popen([PY, "run_digest.py", "digest", "--account", str(aid), "--name", name],
                                    cwd=HERE, stdout=fh, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, start_new_session=True)
        return True, f"building the digest, pid {proc.pid}"
    return await _gated(op, "experiment.digest", body, name, _launch)


@app.get("/api/v2/experiments")
async def experiments(account_id: int | None = None, name: str | None = None,
                      op: Operator = Depends(operator)):
    """This account's experiments, and with `name` that one's digest page."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    _require_account_access(aid, op)

    def _read() -> dict:
        root = os.path.join(HERE, "logs", "experiments")
        rows = []
        for n in sorted(os.listdir(root)) if os.path.isdir(root) else []:
            try:
                with open(os.path.join(root, n, "bookmark.json"), encoding="utf-8") as fh:
                    mark = json.load(fh)
            except (OSError, ValueError):
                continue
            if mark.get("account") != aid:
                continue
            dj = os.path.join(root, n, "digest.json")
            building = any(f"run_digest.py digest --account {aid} --name {n}" in ln for ln in
                           subprocess.run(["ps", "-eo", "args="], capture_output=True, text=True).stdout.splitlines())
            rows.append({"name": n, "startedAt": mark.get("startedAt"), "building": building,
                         "digestAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(os.path.getmtime(dj)))
                         if os.path.isfile(dj) else None})
        out: dict = {"experiments": rows}
        if name:
            md = os.path.join(_experiment_dir(name), "digest.md")
            if os.path.isfile(md) and any(r["name"] == name for r in rows):
                with open(md, encoding="utf-8") as fh:
                    out["digest"] = fh.read()
        return out
    return await _off_loop(_read)


@app.get("/api/v2/identities/status")
async def identities_status(account_id: int | None = None, op: Operator = Depends(operator)):
    """How many users are mapped, and how the last build went."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    _require_account_access(aid, op)

    def _read() -> dict:
        log = _identity_map_log_path(aid)
        running = False
        needle = (f"--account-id {aid}"
                  if aid is not None else None)
        ps = subprocess.run(["ps", "-eo", "args="], capture_output=True,
                            text=True).stdout
        for line in ps.splitlines():
            if ("init-db" in line and "--auto-map" in line
                    and "grep" not in line
                    and (needle is None or needle in line)):
                running = True
                break
        tail: list[str] = []
        if os.path.isfile(log):
            with open(log, encoding="utf-8", errors="replace") as fh:
                tail = [ln.rstrip() for ln in fh.readlines()[-25:]]
        return {"running": running,
                "mapped": cpdb.identity_count(aid),
                "tail": tail}

    return await _off_loop(_read)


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


@app.get("/api/v2/benchmark/results")
async def benchmark_results(op: Operator = Depends(operator)):
    # Operator tooling, same rule as the other status reads.
    require_reader(op)
    """Every completed run, newest first, read from benchmarks/*.json."""
    def _read() -> list[dict]:
        d = os.path.join(HERE, "benchmarks")
        if not os.path.isdir(d):
            return []
        out = []
        for name in sorted(os.listdir(d), reverse=True):
            if not name.endswith(".json") or name.endswith("-acl.json"):
                continue
            try:
                with open(os.path.join(d, name), encoding="utf-8") as fh:
                    r = json.load(fh)
                # Re-judge rather than trust the stored verdict.
                #
                # `passed` was written by whatever judge existed when the run
                # finished, and that judge has had real gates added since --
                # a crashed run that migrated 0 files is sitting in this
                # directory recorded as PASS. Replaying the current gates
                # over the stored numbers keeps history comparable instead of
                # leaving a known-false green row to be compared against.
                verdict, stale = r.get("passed"), False
                try:
                    import benchmark_run
                    verdict, _ = benchmark_run.judge(
                        dict(r), set(r.get("deadAccountsExcluded") or []))
                    stale = bool(r.get("passed")) != bool(verdict)
                except Exception:  # noqa: BLE001 - an unjudgeable old record
                    # keeps its stored verdict rather than vanishing.
                    logging.getLogger(__name__).debug("ignored an error", exc_info=True)
                out.append({
                    "file": name, "label": r.get("label"),
                    "startedAt": r.get("startedAt"), "passed": verdict,
                    "verdictRestated": stale,
                    "storedPassed": r.get("passed"),
                    "elapsedS": r.get("elapsedS"), "secPerFile": r.get("secPerFile"),
                    "totalFiles": r.get("totalFiles"),
                    "driveFileWorkers": (r.get("config") or {}).get("driveFileWorkers"),
                    "fidelityPct": (r.get("acl") or {}).get("fidelityPct"),
                    "extraGrants": (r.get("acl") or {}).get("extraGrants"),
                    # From the re-judge above when it ran, so the reason a row
                    # reads FAIL is the reason the current gates give.
                    "failures": r.get("failures", []),
                    "migrateReturnCode": r.get("migrateReturnCode"),
                })
            except (OSError, ValueError):
                continue
        return out
    return await _off_loop(_read)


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


@app.get("/api/v2/benchmark/running")
async def benchmark_running(op: Operator = Depends(operator)):
    # Operator tooling, same rule as the other status reads.
    require_reader(op)
    """Is a benchmark in flight, and how far along?

    Read from the process table rather than a pidfile, which goes stale after
    a hard kill. The phase comes from which child process is alive, so it
    stays accurate even when the benchmark's own output was redirected
    somewhere this server cannot see.
    """
    def _check() -> dict:
        ps = subprocess.run(["ps", "-eo", "pid=,etime=,args="],
                            capture_output=True, text=True).stdout
        lines = [ln.strip() for ln in ps.splitlines() if "grep" not in ln]

        found = None
        for line in lines:
            if "benchmark_run.py" in line:
                pid, etime, args = line.split(maxsplit=2)
                parts = args.split()
                label = parts[parts.index("--label") + 1] if "--label" in parts else ""
                found = {"running": True, "pid": int(pid), "label": label,
                         "elapsedS": _etime_seconds(etime)}
                break
        if not found:
            return {"running": False}

        phase, phase_label = "starting", "Starting up"
        for key, needle, human in _BENCH_PHASES:
            if any(needle in ln and "benchmark_run.py" not in ln for ln in lines):
                phase, phase_label = key, human
                break
        else:
            # Every child has exited but the parent is alive: it is scoring
            # the run. Saying "starting" there would be actively misleading
            # at the one moment the operator most wants to know it is nearly
            # done.
            if found["elapsedS"] > 30:
                phase, phase_label = "judging", "Judging the run"

        # Failures are counted from when this run started, not all-time.
        # audit_log survives reset_drive_ledger.py, so an unscoped count
        # shows yesterday's failures against today's run.
        started = time.gmtime(time.time() - found["elapsedS"])
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", started)
        found.update({"phase": phase, "phaseLabel": phase_label,
                      "phases": [p[0] for p in _BENCH_PHASES],
                      "progress": cpdb.drive_migrated_counts(since_iso=since)})
        return found
    return await _off_loop(_check)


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


def ab_default(results_path: str = AB_RESULTS) -> dict | None:
    """The benchmark's winner -- fewest errors, then fastest, among arms whose own check ran --
    which new runs use when they name no transfer or mail mode (operator, 2026-10-31: "set the
    default now"). None while no arm qualifies, and runs keep the configured defaults."""
    return ab_view(os.devnull, results_path).get("best")


@app.get("/api/v2/benchmark/ab")
async def benchmark_ab(op: Operator = Depends(operator)):
    require_reader(op)
    return await _off_loop(ab_view, os.path.join(HERE, "logs", "ab_progress.json"), AB_RESULTS)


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


@app.get("/api/v2/ai/status")
async def ai_status(op: Operator = Depends(operator)):
    require_reader(op)
    def _s() -> dict:
        key = _groq_key()
        return {"configured": bool(key),
                "keyMask": (key[:4] + "•" * 10) if key else "",
                "model": ai_diagnostics.DEFAULT_MODEL,
                "logFile": os.path.basename(_newest_log() or "") or None}
    return await _off_loop(_s)


@app.post("/api/v2/ai/key")
async def ai_save_key(body: SaveAiKey, op: Operator = Depends(operator)):
    """Writes a credential to env.sh, so admin-only and audited like any
    other write -- but it changes nothing in either tenant."""
    def _save() -> tuple[bool, str]:
        ai_diagnostics.write_key(_env_path(), body.key)
        return True, "Groq key saved to env.sh"
    return await _gated(op, "ai.save_key", body, "env.sh", _save)


@app.post("/api/v2/ai/context")
async def ai_context(body: AnalyzeRequest,
                     op: Operator = Depends(operator)):
    """The exact payload analyze would send, without sending it.

    Separate endpoint on purpose: the log tail carries real user addresses
    and real file names, and an operator is entitled to read what leaves
    the building before it does.
    """
    require_login(op)

    def _c() -> dict:
        ctx = ai_diagnostics.gather_context(
            cpdb._db_path(), _newest_log(), body.since_iso)
        return {"context": ctx, "chars": len(ctx)}
    return await _off_loop(_c)


@app.post("/api/v2/ai/analyze")
async def ai_analyze(body: AnalyzeRequest, op: Operator = Depends(operator)):
    """Read-only, so viewers may run it -- but it does ship log content to a
    third party, so who ran it is recorded."""
    require_login(op)
    def _run() -> dict:
        key = _groq_key()
        ctx = ai_diagnostics.gather_context(
            cpdb._db_path(), _newest_log(), body.since_iso)
        md, err = ai_diagnostics.analyze(ctx, key, body.prompt)
        return {"markdown": md, "error": err, "context": ctx,
                "model": ai_diagnostics.DEFAULT_MODEL,
                "actor": op.name}
    result = await _off_loop(_run)
    try:
        await _off_loop(
            cpdb.begin_action, op.name, op.role, "ai.analyze",
            f"sent {len(result['context'])} chars of live state to Groq",
            "groq")
    except Exception:  # noqa: BLE001 - the audit row must not break the panel
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
    return result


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


@app.post("/api/v2/coverage/start")
async def coverage_start(body: StartCoverage, op: Operator = Depends(operator)):
    aid = _resolve_account(body, op)

    def _launch() -> tuple[bool, str]:
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        out = os.path.join(_coverage_log_dir(), f"coverage-{stamp}.json")
        err = os.path.join(_coverage_log_dir(), f"coverage-{stamp}.err")
        argv = [PY, "coverage_audit.py", "--json", "--allow-absent"]
        if aid is not None:        # the caller's own ledger, never the legacy one (an account's source is not the default's)
            argv += ["--account-id", str(aid)]
        with open(out, "wb") as o, open(err, "wb") as e:
            proc = subprocess.Popen(argv, cwd=HERE, stdout=o, stderr=e,
                                    stdin=subprocess.DEVNULL,
                                    start_new_session=True)
        return True, f"coverage audit started pid {proc.pid} -> {out}"
    return await _gated(op, "coverage.start", body, "source", _launch)


@app.get("/api/v2/coverage/status")
async def coverage_status(op: Operator = Depends(operator)):
    # Operator tooling, same rule as the other status reads.
    require_reader(op)
    def _check() -> dict:
        ps = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True,
                            text=True).stdout
        running = any("coverage_audit.py" in ln and "grep" not in ln
                      for ln in ps.splitlines())

        d = _coverage_log_dir()
        candidates = sorted(
            (f for f in os.listdir(d) if f.startswith("coverage-") and f.endswith(".json")),
            reverse=True)
        if not candidates:
            return {"running": running, "result": None}
        latest = os.path.join(d, candidates[0])
        try:
            with open(latest, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            # A run that is still writing, or crashed mid-write. Neither is
            # an error worth surfacing over `running`, which already tells
            # the caller whether to expect the file to change.
            return {"running": running, "result": None}
        rows = data.get("rows", [])
        return {
            "running": running,
            "file": candidates[0],
            "result": {
                "rows": rows,
                "counts": {
                    "covered": sum(1 for r in rows if r["verdict"] == "COVERED"),
                    "absent": sum(1 for r in rows if r["verdict"] == "ABSENT"),
                    "unprobed": sum(1 for r in rows if r["verdict"] == "UNPROBED"),
                },
                "errors": (data.get("totals") or {}).get("errors", {}),
                "externalSharedWithMe":
                    (data.get("totals") or {}).get("external_shared_with_me", 0),
                "migrateExternalShares":
                    (data.get("totals") or {}).get("migrate_external_shares", False),
            },
        }
    return await _off_loop(_check)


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
@app.get("/api/v2/dwd/status")
async def dwd_status(tenant: str = "source", account_id: int | None = None,
                     op: Operator = Depends(operator)):
    # require_admin, not require_login: these keep the documented
    # X-Operator path working for an SSH-tunnel operator with no
    # SaaS account, while still refusing a caller presenting nothing
    # at all -- which is how the OAuth client id and this tenant's
    # granted scopes were readable from the public internet.
    require_reader(op)
    if tenant not in ("source", "target"):
        raise HTTPException(400, "tenant must be source or target")
    # Explicit account_id, not just op.account_id: a superadmin reading this
    # while looking at a domain SeedDomainPicker surfaced from a DIFFERENT
    # account (that picker lists every account's, by design) got THEIR OWN
    # key path back -- one layer short of the bug already fixed once below,
    # which only covered a lone SaaS tenant reading its own delegation.
    target_account = account_id if account_id is not None else op.account_id
    _require_account_access(target_account, op)

    def _check() -> dict:
        try:
            import verify_scopes
            from config import Settings

            # Scoped to the CALLER's account by default. This read bare
            # Settings(), so every SaaS account was shown the legacy env.sh
            # tenant's delegation instead of its own -- and since those are
            # different tenants, the answer was a confident "0/N scopes
            # live, all missing" for delegation that was demonstrably
            # working. Confirmed live: this endpoint reported 0/14 for
            # account 7's source while that same key impersonated two of
            # its users and read their mailboxes in the same minute.
            s = Settings(account_id=target_account)
            key, subject = verify_scopes._key_and_subject(s, tenant)
            if not os.path.isfile(key):
                return {"tenant": tenant, "checked": False,
                       "error": f"no service-account key at {key}"}
            if not subject:
                return {"tenant": tenant, "checked": False,
                       "error": f"{tenant.upper()}_ADMIN is not set"}
            scopes = verify_scopes.required_scopes(s, tenant)
            rows = verify_scopes.verify(s, tenant, scopes)
            missing = [r["scope"] for r in rows if not r["ok"]]
            client_id = ""
            try:
                with open(key, encoding="utf-8") as fh:
                    client_id = json.load(fh).get("client_id", "")
            except (OSError, ValueError):
                pass

            # An API can be ENABLED and still unusable -- Chat needs an app
            # configured in the console before it stops 404ing. Surfaced
            # here so the panel does not show all-green over a service that
            # cannot make a single call.
            caveats = []
            try:
                import ensure_apis
                api_res = ensure_apis.ensure(s, tenant, do_enable=False)
                for api, note in ensure_apis.NEEDS_CONSOLE_CONFIG.items():
                    if api_res.get("states", {}).get(api) != "ENABLED":
                        continue
                    # Chat is the only entry, and it can now be ASKED rather
                    # than assumed. The static note fired for every tenant
                    # forever -- identical before and after somebody did the
                    # console step -- so it could never confirm one was done
                    # and people learned to skim it. It sat over a 200-user
                    # seed that produced 193 chat 404s.
                    if api == "chat.googleapis.com":
                        usable, why = ensure_apis.chat_app_configured(s, tenant)
                        if usable is True:
                            continue          # genuinely fine: say nothing
                        note = why if usable is False else note
                    caveats.append({"api": api, "note": note})
            except Exception:      # noqa: BLE001 - advisory only
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)

            return {"tenant": tenant, "checked": True, "clientId": client_id,
                    "live": len(rows) - len(missing), "total": len(rows),
                    "missing": missing, "caveats": caveats}
        except Exception as exc:      # noqa: BLE001 - report, do not 500
            return {"tenant": tenant, "checked": False, "error": str(exc)[:200]}
    return await _off_loop(_check)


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


@app.post("/api/v2/gcp/provision")
async def gcp_provision(body: StartProvisionGcp, op: Operator = Depends(operator)):
    def _launch() -> tuple[bool, str]:
        out = _gcp_state_path(op.account_id)
        argv = [PY, "provision_gcp.py",
                "--source-domain", body.source_domain,
                "--target-domain", body.target_domain, "--json"]
        if body.org_id:
            argv += ["--org-id", body.org_id]
        if body.dry_run:
            argv.append("--dry-run")
        if body.force:
            argv.append("--force")
        if op.account_id is not None:
            # --account-id: present in argv, not just used to pick the
            # output path, so the status endpoint's ps-grep can tell two
            # accounts' provisioning runs apart. --keys-dir: writes this
            # account's key files under its own keys/{id}/, matching where
            # accounts_auth.create_account already pointed its
            # tenant_configs rows, instead of the shared keys/ two-slot
            # default every account would otherwise collide on.
            argv += ["--account-id", str(op.account_id),
                     "--keys-dir", os.path.join("keys", str(op.account_id))]
        # Truncate first: a stale result from a previous run left on disk
        # would be served as this run's progress for as long as it takes
        # gcloud to produce the first byte.
        with open(out, "w", encoding="utf-8") as fh:
            json.dump({"running": True, "startedAt": time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, fh)
        err = os.path.join(os.path.dirname(out), "gcp-provision.err")
        with open(out + ".partial", "wb") as o, open(err, "wb") as e:
            proc = subprocess.Popen(argv, cwd=HERE, stdout=o, stderr=e,
                                    stdin=subprocess.DEVNULL,
                                    start_new_session=True)
        return True, (f"provisioning started pid {proc.pid}"
                      f"{' (dry run)' if body.dry_run else ''}")
    return await _gated(op, "gcp.provision", body,
                        f"{body.source_domain}->{body.target_domain}", _launch)


@app.get("/api/v2/gcp/status")
async def gcp_status(op: Operator = Depends(operator)):
    """Progress of the most recent provisioning run.

    provision_gcp.py writes its JSON in one go at the end, so a run in
    flight has a `.partial` file that is not yet valid JSON. That is
    reported as running rather than as an error -- the alternative is a UI
    that flashes 'failed' for the whole minute a project takes to create.
    """
    # require_admin, not require_login: these keep the documented
    # X-Operator path working for an SSH-tunnel operator with no
    # SaaS account, while still refusing a caller presenting nothing
    # at all -- which is how the OAuth client id and this tenant's
    # granted scopes were readable from the public internet.
    require_reader(op)
    def _read() -> dict:
        needle = (f"--account-id {op.account_id}" if op.account_id is not None
                  else "provision_gcp.py")
        running = any("provision_gcp.py" in ln and needle in ln and "grep" not in ln
                      for ln in subprocess.run(
                          ["ps", "-eo", "args="], capture_output=True,
                          text=True).stdout.splitlines())
        partial = _gcp_state_path(op.account_id) + ".partial"
        result = None
        for path in (partial, _gcp_state_path(op.account_id)):
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict) and "sides" in data:
                    result = data
            except (OSError, ValueError):
                continue
        return {"running": running, "result": result}
    return await _off_loop(_read)


@app.post("/api/v2/apis/enable")
async def apis_enable(body: WriteAction, op: Operator = Depends(operator)):
    """Turn on any Cloud API that is off, on both tenants.

    Separate from provisioning because it is the common repair: an existing
    deployment that gains a service (contacts, tasks, chat) needs the API
    switched on, and nothing else. Needs the service account to hold
    serviceusage.serviceUsageAdmin -- which provision_gcp grants, and
    which older hand-made projects will not have.
    """
    def _run() -> tuple[bool, str]:
        import ensure_apis
        from config import Settings

        # The caller's own projects. Bare Settings() enabled APIs on the
        # LEGACY tenant's project and reported success, leaving the
        # account's actual project untouched and still broken -- a write
        # aimed at the wrong tenant, reported as done.
        s = Settings(account_id=op.account_id)
        done, failed = [], []
        for tenant in ("source", "target"):
            res = ensure_apis.ensure(s, tenant, do_enable=True)
            for api, err in (res.get("enabled_now") or {}).items():
                (failed if err else done).append(f"{tenant}:{api}")
        if failed:
            return False, (f"enabled {len(done)}, could not enable: "
                           f"{', '.join(failed[:4])}")
        return True, (f"enabled {len(done)} API(s)" if done
                      else "nothing to do — all required APIs already on")
    return await _gated(op, "apis.enable", body, "both tenants", _run)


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


@app.post("/api/v2/keys/restore")
async def restore_key(body: RestoreKey, op: Operator = Depends(operator)):
    """Put back the key most recently set aside for this slot. Live: setting up another
    pair on gorkhatweed's account moved its keys aside, and only a shell could put them
    back. Never over a key on file; the set-aside copy stays; readiness then asks Google."""
    require_admin(op)
    aid = _resolve_account(body, op)

    def _put_back() -> tuple[bool, str]:
        import shutil
        cfg = accounts_auth.get_tenant_config(aid, body.side) or {}
        rel = cfg.get("sa_key_path") or os.path.join("keys", str(aid), f"{body.side}-sa.json")
        dest = rel if os.path.isabs(rel) else os.path.join(HERE, rel)
        if os.path.isfile(dest) and os.path.getsize(dest) > 0:
            return False, "a key is already on file for this side -- nothing to put back"
        found = []
        for name in os.listdir(os.path.dirname(dest)) if os.path.isdir(os.path.dirname(dest)) else []:
            m = _SET_ASIDE.search(name)
            if name.startswith(os.path.basename(dest) + ".") and m:
                try:
                    with open(os.path.join(os.path.dirname(dest), name), encoding="utf-8") as fh:
                        k = json.load(fh)
                except (OSError, ValueError):
                    continue
                if k.get("private_key") and k.get("client_email"):
                    found.append((m.group(2), name, k.get("project_id")))
        if not found:
            return False, "no set-aside key for this side"
        when, name, project = max(found)
        shutil.copy2(os.path.join(os.path.dirname(dest), name), dest)
        os.chmod(dest, 0o600)
        return True, f"put back {name} (project {project}); readiness will confirm it with Google"
    return await _gated(op, "keys.restore", body, f"account:{aid}:{body.side}", _put_back)


class RedoFullSetup(WriteAction):
    account_id: int | None = None
    side: Literal["source", "target"]


@app.post("/api/v2/full-setup/redo")
async def full_setup_redo(body: RedoFullSetup, op: Operator = Depends(operator)):
    """Run this side's setup again, in one click, with the admin login an earlier setup
    kept (admin_secrets, root-only) -- refused unless that login is on the domain set up
    in this slot now."""
    import admin_secrets
    require_admin(op)
    aid = _resolve_account(body, op)
    cfg = accounts_auth.get_tenant_config(aid, body.side) or {}
    domain = (cfg.get("domain") or "").strip().lower()
    email, password = admin_secrets.teardown_login(aid, body.side)
    if not domain or not password or email.rsplit("@", 1)[-1].lower() != domain:
        raise HTTPException(409, f"no kept admin login for {domain or 'this slot'}; "
                                 "set it up from the Setup Wizard once")
    return await full_setup_start(StartFullSetup(
        reason=body.reason, side=body.side, domain=domain, admin_email=email,
        admin_password=password, account_id=aid, dry_run=False), op)


@app.post("/api/v2/full-setup/start")
async def full_setup_start(body: StartFullSetup, op: Operator = Depends(operator)):
    """Runs full_setup.py detached.

    Only works where THIS process runs: full_setup drives a real browser
    through dwd_helper and shells to gcloud, neither of which exist on the
    headless VPS this control plane usually runs on. It fails the same clean
    way provision_gcp already does there ("gcloud is not installed") rather
    than hanging -- so pointing the UI at a VPS-hosted control plane for this
    one action degrades to a clear error, not a stuck spinner.

    The password goes to the child process's environment via subprocess env=,
    never through a shell string, and is not present anywhere in this
    handler's own logging.
    """
    # Re-provisioning is the one destructive shape this endpoint has: it
    # abandons the current service account and client ID, so the delegation
    # in place stops applying until this run re-grants it. Typed
    # confirmation of the domain, on top of the Reason Code every write
    # carries -- the same gate reset-target uses, and for the same reason:
    # getting the wrong tenant here costs a working setup.
    if body.reprovision and body.confirm_domain.strip().lower() != body.domain.strip().lower():
        raise HTTPException(
            400, f"re-provisioning {body.domain} replaces its Cloud project, "
                 f"service account and client ID, and the delegation in place "
                 f"stops applying until this run re-grants it. Type the domain "
                 f"to confirm.")

    setup_account = _resolve_account(body, op)

    def _launch() -> tuple[bool, str]:
        # Inlined rather than routed through _run_admitted: this launch's
        # Popen call is already bespoke (file-redirected output,
        # start_new_session=True), unlike migrate_start's plain PIPE case
        # that helper was written for -- forcing both through one shape
        # would cost more than it shares.
        admitted, admit_msg = job_admission.try_admit(setup_account, "full_setup")
        if not admitted:
            return False, admit_msg
        out = _full_setup_state_path(body.side, setup_account)
        partial = out + ".partial"
        progress = out + ".progress"
        argv = [PY, "full_setup.py", "--side", body.side,
                "--domain", body.domain, "--admin", body.admin_email,
                "--progress-file", progress, "--json"]
        if body.org_id:
            argv += ["--org-id", body.org_id]
        if body.dry_run:
            argv.append("--dry-run")
        if body.reprovision:
            argv.append("--reprovision")
        if body.scopes:
            argv += ["--scopes", ",".join(body.scopes)]
        if body.seed and body.side == "source":
            argv += ["--seed", "--scale", body.seed_scale]
            if body.create_users:
                argv.append("--create-users")
        if body.provision_users and body.side == "target":
            argv.append("--provision-users")
        if setup_account is not None:
            # --account-id: makes the ps-grep in full_setup_status below
            # unambiguous between two accounts both setting up the same
            # side. --keys-dir: that account's own key files, matching
            # where its tenant_configs rows already point.
            argv += ["--account-id", str(setup_account),
                     "--keys-dir", os.path.join("keys", str(setup_account))]

        env = dict(os.environ)
        env["DWD_PASSWORD"] = body.admin_password
        import domain_guard
        # Never a government admin's password on this box (teardown is by hand there).
        if (body.keep_login and not body.dry_run and setup_account is not None
                and not domain_guard.is_government(body.domain)):
            import admin_secrets
            admin_secrets.save_teardown_login(setup_account, body.side, body.admin_email,
                                              body.admin_password)
        # Truncate any previous result first, same reasoning as gcp-provision:
        # a stale file would be served as this run's progress until gcloud
        # produces its first byte. A stale .progress is worse than a stale
        # result -- a leftover "97%, saving tenant configuration" from a
        # PRIOR run would render as this run's progress for the several
        # seconds before it writes its own first checkpoint.
        with open(out, "w", encoding="utf-8") as fh:
            json.dump({"running": True, "domain": body.domain.strip().lower()}, fh)
        try:
            os.remove(progress)
        except OSError:
            pass
        with open(partial, "wb") as o, \
             open(os.path.join(os.path.dirname(out), f"full-setup-{body.side}.err"), "wb") as e:
            proc = subprocess.Popen(argv, cwd=HERE, stdout=o, stderr=e,
                                    stdin=subprocess.DEVNULL, env=env,
                                    start_new_session=True)

        def _wait_then_release() -> None:
            proc.wait()
            # setup_account, not op.account_id: admitted under the tenant
            # being set up, so releasing the caller's slot would leave the
            # real one held forever and block every later job on it.
            job_admission.release(setup_account, "full_setup")
        threading.Thread(target=_wait_then_release, daemon=True).start()
        return True, f"full setup started pid {proc.pid} for {body.side}"
    # Target/domain names the tenant, never the password -- audited like
    # every other write, minus the one field that must not be recorded.
    return await _gated(op, "full_setup.start", body,
                        f"{body.side}:{body.domain}", _launch)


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


@app.post("/api/v2/full-setup/stop")
async def full_setup_stop(body: StopFullSetup, op: Operator = Depends(operator)):
    """Kill this side's setup -- the browser and gcloud with it -- so it can be started
    again. A sign-in stuck on a challenge the server's browser cannot answer (Google
    asking it for a phone number) otherwise waits out its whole timeout."""
    require_admin(op)
    aid = _resolve_account(body, op)

    def _stop() -> tuple[bool, str]:
        pid = _full_setup_pid(body.side, aid)
        if pid is None:
            return False, f"no {body.side} setup is running"
        # start_new_session=True made it a group leader: the group is the browser too.
        os.killpg(pid, 9)
        out = _full_setup_state_path(body.side, aid)
        try:
            with open(out, encoding="utf-8") as fh:
                domain = json.load(fh).get("domain")
        except (OSError, ValueError):
            domain = None
        with open(out, "w", encoding="utf-8") as fh:
            json.dump({"side": body.side, "ok": False, "phases": [], "interrupted": True,
                       "domain": domain, "error": "stopped by you -- start it again"}, fh)
        return True, f"SIGKILL -> group {pid}"
    return await _gated(op, "full_setup.stop", body, body.side, _stop)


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


@app.post("/api/v2/full-setup/notice")
async def full_setup_notice(body: FullSetupNotice, op: Operator = Depends(operator)):
    """Audited, account/run-specific approval, never a saved blanket acceptance."""
    require_admin(op)
    aid = _resolve_account(body, op)

    def _respond() -> tuple[bool, str]:
        if _full_setup_pid(body.side, aid) is None:
            return False, f"no {body.side} setup is running"
        import setup_notices
        try:
            setup_notices.write_decision(
                _full_setup_state_path(body.side, aid) + ".progress",
                body.request_id, body.notice_hash, body.decision)
        except (OSError, ValueError, KeyError) as exc:
            return False, str(exc)
        return True, "Notice response recorded for this setup only; Google must still confirm the next step."
    return await _gated(op, "full_setup.notice", body, body.side, _respond)


@app.post("/api/v2/full-setup/code")
async def full_setup_code(body: FullSetupCode, op: Operator = Depends(operator)):
    """The code Google showed the operator after they signed in on their own device,
    for the setup's gcloud waiting on it (gcloud_browser_auth._await_device)."""
    require_admin(op)
    aid = _resolve_account(body, op)

    def _hand() -> tuple[bool, str]:
        if _full_setup_pid(body.side, aid) is None:
            return False, f"no {body.side} setup is running"
        path = _full_setup_state_path(body.side, aid) + ".progress.code"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body.code.strip())
        return True, f"code handed to the {body.side} setup"
    return await _gated(op, "full_setup.code", body, body.side, _hand)


@app.get("/api/v2/full-setup/status")
async def full_setup_status(side: str, account: int | None = None,
                            op: Operator = Depends(operator)):
    # require_admin, not require_login: these keep the documented
    # X-Operator path working for an SSH-tunnel operator with no
    # SaaS account, while still refusing a caller presenting nothing
    # at all -- which is how the OAuth client id and this tenant's
    # granted scopes were readable from the public internet.
    require_reader(op)
    if side not in ("source", "target"):
        raise HTTPException(400, "side must be source or target")
    # A superadmin can start a setup on another account's tenant, so they
    # have to be able to watch it. Without this the launch succeeds and the
    # status endpoint reports on the caller's own empty account forever.
    watching = op.account_id if account is None else account
    if account is not None:
        _require_account_access(account, op)

    def _read() -> dict:
        pid = _full_setup_pid(side, watching)
        running = pid is not None
        out = _full_setup_state_path(side, watching)
        partial = out + ".partial"
        result = None
        # When it was written, so a stale failure cannot read as a current
        # one. A TimeoutExpired from a run that died the previous evening
        # sat under "Last setup run: failed" with nothing to date it, on a
        # page beside a healthy tenant -- and the timeout it named had
        # already been removed from the code by then.
        result_at = None
        launched_for = None
        for path in (partial, out):
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                if path == out and isinstance(data, dict):
                    launched_for = data.get("domain")
                if isinstance(data, dict) and "phases" in data:
                    result = data
                    result_at = os.path.getmtime(path)
            except (OSError, ValueError):
                continue
        # Which domain the result belongs to: the card shows it only beside that domain
        # (a September run's "interrupted" sat under a new pair set up in October).
        if result is not None and not result.get("domain"):
            result = {**result, "domain": launched_for}

        progress_pct = progress_label = challenge = handoff = None
        notices = (result or {}).get("notices", [])
        if running:
            # Only meaningful while something is actually running -- once
            # it isn't, this is the last checkpoint a (possibly crashed)
            # run happened to reach, not the current state of anything.
            try:
                with open(out + ".progress", encoding="utf-8") as fh:
                    prog = json.load(fh)
                progress_pct = prog.get("pct")
                progress_label = prog.get("label")
                # A 2-Step prompt on the sign-in the run is blocked on. The
                # browser is headless, so this is the only place it can be
                # seen -- without it the phase just sits there until it
                # times out and reports "likely 2FA".
                challenge = prog.get("challenge") or None
                # A sign-in moved to the operator's own device: what to open there.
                handoff = prog.get("handoff") or None
                notices = prog.get("notices", [])
            except (OSError, ValueError):
                pass
        # The run's own transcript (its stderr, truncated at each launch), for the Jobs
        # page's log: a percentage and a label were all it ever showed of a setup.
        log_lines: list[str] = []
        if running:
            try:
                with open(os.path.join(os.path.dirname(out), f"full-setup-{side}.err"),
                          encoding="utf-8", errors="replace") as fh:
                    log_lines = [x.rstrip() for x in fh if x.strip()][-200:]
            except OSError:
                pass
        # `{"running": true}` in the state file, specifically -- not merely
        # that the file exists. The launcher writes that marker the moment
        # it starts a child and nothing else ever does, so it means "a run
        # began here and never wrote a result". A file that exists for any
        # other reason, or a tenant that has simply never been set up, is
        # not a crash and must not be reported as one. (Caught by
        # test_status_reports_not_running_with_no_result_by_default, which
        # is exactly the case the first version of this got wrong.)
        launched_and_gone = False
        if not running and result is None:
            try:
                with open(out, encoding="utf-8") as fh:
                    launched_and_gone = json.load(fh).get("running") is True
            except (OSError, ValueError):
                launched_and_gone = False
        if launched_and_gone:
            # Started, gone, and left nothing behind. The child writes its
            # result as JSON on stdout (-> .partial); a traceback goes to
            # stderr instead, so a crash leaves an empty .partial and a
            # state file still reading {"running": true}. `running` is a ps
            # scan so it correctly says no -- and the run then simply
            # vanished from the UI with no failure and no reason, while the
            # traceback sat unread in the .err beside it.
            #
            # Live: a `huge` seed passed full_setup's 2-hour subprocess
            # timeout while still working, subprocess killed it, and the
            # TimeoutExpired escaped run_full_setup. The operator saw a card
            # at 99% and then nothing at all.
            err = os.path.join(os.path.dirname(out), f"full-setup-{side}.err")
            why = ""
            try:
                with open(err, encoding="utf-8", errors="replace") as fh:
                    lines = [x.rstrip() for x in fh if x.strip()]
                # The exception line is the useful one; the frames above it
                # are this file's own plumbing.
                # An exception line, or nothing. The last line of a log is
                # not a reason -- for a run that was killed cleanly it is
                # just the last thing it happened to print.
                why = next((x for x in reversed(lines)
                            if "Error" in x or "Exception" in x
                            or "Timeout" in x), "")
            except OSError:
                pass
            # Only when the reason can actually be shown. A state file
            # saying {"running": true} survives forever after a crash, so
            # synthesising on that alone would report the same days-old
            # failure on every later call -- and would invent one for a
            # launch that left no trace at all. An exception line in the
            # .err is the evidence that something died AND the thing worth
            # telling the operator; without it there is nothing useful to
            # say and the honest answer stays "no result".
            if why:
                result = {"ok": False, "crashed": True, "phases": [{
                    "name": f"setup ({side})", "status": "failed",
                    "detail": why[:300],
                }]}
        # Older versions waited at a billing notice and eventually reported a
        # generic timeout/interruption. Keep the interruption, but explain the
        # observed blocker without rerunning sign-in or changing saved state.
        if not running and result and not result.get("ok") and not result.get("actionRequired"):
            try:
                from dwd_helper import recorded_console_blocker
                err_path = os.path.join(os.path.dirname(out), f"full-setup-{side}.err")
                with open(err_path, encoding="utf-8", errors="replace") as fh:
                    fh.seek(0, os.SEEK_END)
                    fh.seek(max(0, fh.tell() - 100_000))
                    previous_lines = fh.read().splitlines()
                blocked = recorded_console_blocker(previous_lines)
                if blocked:
                    result = {**result, "actionRequired": blocked}
            except (OSError, ValueError):
                pass
        return {"running": running, "pid": pid, "result": result,
                "progressPct": progress_pct, "progressLabel": progress_label,
                "challenge": challenge, "handoff": handoff,
                "resultAt": result_at, "lines": log_lines, "notices": notices}
    return await _off_loop(_read)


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
    from config import Settings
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


def _source_guard_one(aid, force: bool = False) -> dict | None:
    """One source-guard check for one account: a protected source with a baseline, not
    yet approved (or `force`). A change Bitport made opens an incident."""
    import domain_guard
    import lifecycle
    import source_guard
    from auth import AuthManager
    from config import Settings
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
        with open(st.source_sa_key, encoding="utf-8") as fh:
            client_id = json.load(fh).get("client_id")
        rep = source_guard.check(AuthManager(st), st, d, client_id)
    finally:
        d.close()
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
    from config import Settings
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


@app.get("/api/v2/source-guard")
async def source_guard_view(account_id: int | None = None, op: Operator = Depends(operator)):
    """The source's baseline and the latest comparison and audit-log reading."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    _require_account_access(aid, op)
    import source_guard
    from db import MigrationDB

    def _read() -> dict:
        path = _account_db_path(aid)
        if not path or not os.path.isfile(path):
            return {"snapshotTakenAt": None, "snapshotUsers": 0, "latest": None}
        d = MigrationDB(path)
        try:
            return source_guard.latest(d)
        finally:
            d.close()
    return await _off_loop(_read)


def _source_guard_baseline(aid) -> None:
    """Count the source afresh: the baseline every later check compares with."""
    import source_guard
    from auth import AuthManager
    from config import Settings
    from db import MigrationDB
    st = Settings(account_id=aid)
    d = MigrationDB(_account_db_path(aid))
    try:
        source_guard.snapshot(AuthManager(st), st, d)
    finally:
        d.close()


@app.post("/api/v2/source-guard")
async def source_guard_run(body: SourceGuardAction, op: Operator = Depends(operator)):
    """Check now, or (re)take the baseline -- both read the source only, in the background."""
    aid = _resolve_account(body, op)

    def _go() -> tuple[bool, str]:
        def work():
            try:
                if body.action == "check":
                    _source_guard_one(aid, force=True)
                else:
                    _source_guard_baseline(aid)
            except Exception as exc:      # noqa: BLE001
                log.warning("source guard %s failed for account %s: %r", body.action, aid, exc)
        threading.Thread(target=work, daemon=True, name=f"source-guard-{aid}").start()
        return True, ("checking the source now; the result appears here in a few minutes"
                      if body.action == "check" else
                      "counting the source now -- the new baseline replaces the old one")
    return await _gated(op, f"source_guard.{body.action}", body, f"account:{aid}", _go)


DMS_RETRY_SEC = int(os.getenv("DMS_RETRY_SEC", "3600"))


def _retry_declined_dms() -> list:
    """Ask again, for every account whose DMS was declined (an open dms_not_started incident). The gate was
    decided once, at the end of the split run, and never again: repairs cut account 3's blockers from 188 to
    9 and nothing started it (8 Nov 2026). The same gate decides; only the moment changes."""
    import run_watch
    started = []
    for inc in run_watch.list_incidents("open", limit=200) + run_watch.list_incidents("acknowledged", limit=200):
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
    """An account with a planned primary-domain rename (domain_rename.py): once Google shows
    both sides renamed, stop its jobs, rewrite its ledger and config, retake the source
    baseline, and start the run that picks the work up -- the Drive migrate again while a
    user is unfinished, otherwise the one-to-one checks."""
    import domain_rename
    for aid in await _off_loop(domain_rename.accounts_pending):
        t = _REPAIR_THREADS.get(aid)
        if t is not None and t.is_alive():
            continue            # a repair thread writes the ledger and is on no Stop list; next sweep
        r = await _off_loop(domain_rename.auto_step, aid, baseline=_source_guard_baseline,
                            apply_fn=_domain_rename_apply_child)
        log.info("domain rename: account %s %s", aid, r.get("state"))
        if not r.get("resume"):
            continue
        op = Operator(name="domain rename", role="admin", account_id=aid, login_id=aid, is_superadmin=True)
        why = "resume after the primary-domain rename"
        try:
            if r["resume"] == "migrate":
                res = await migrate_start(StartMigration(reason=why, account_id=aid, services=["drive"],
                                                         checks_after_run=True), op)
            else:
                res = await one_to_one_run(RunVerification(reason=why, account_id=aid), op)
            got = json.loads(res.body)
            ok, detail = bool(got.get("ok")), str(got.get("detail"))
        except HTTPException as exc:
            ok, detail = False, f"{exc.status_code}: {exc.detail}"
        except Exception as exc:      # noqa: BLE001
            ok, detail = False, repr(exc)
        await _off_loop(domain_rename.resumed, aid, r["resume"], ok, detail)


async def _housekeeping_loop() -> None:
    """Every 15 minutes: clear stale scratch files, trim the journal on a full-ish disk, and
    open an incident before the disk is full (housekeeping.py) -- live, a full disk failed
    every write of the dharan -> s. run."""
    import housekeeping
    import run_watch
    from config import Settings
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


def _teardown_state_path(account_id: int | None) -> str:
    d = os.path.join(HERE, "logs", str(account_id) if account_id is not None else "legacy")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "teardown.json")


@app.get("/api/v2/teardown/known")
async def teardown_known(op: Operator = Depends(operator)):
    """What is actually on file to tear down.

    teardown_start needs a project id or a DWD client id and can discover
    neither -- they live inside the service-account key, not in
    tenant_configs. So the page asked an operator to type identifiers that
    nothing in the UI ever showed them, which in practice means SSH-ing in
    to cat a JSON file.

    Superadmins see every account because the tenants worth tearing down
    are usually somebody else's abandoned trial; everyone else sees their
    own two rows.
    """
    require_reader(op)
    accounts = (accounts_auth.list_accounts() if op.is_superadmin
                else [{"id": op.account_id, "email": "", "name": ""}])
    out = []
    for acct in accounts:
        aid = acct.get("id")
        if aid is None:
            continue
        for side in ("source", "target"):
            try:
                cfg = accounts_auth.get_tenant_config(aid, side) or {}
            except (ValueError, sqlite3.Error):
                continue
            key_path = cfg.get("sa_key_path") or ""
            row = {"accountId": aid, "accountEmail": acct.get("email", ""),
                   "side": side, "domain": cfg.get("domain") or "",
                   "adminEmail": cfg.get("admin_email") or "",
                   "keyPath": key_path, "projectId": "", "clientId": "",
                   "keyPresent": False}
            # The two identifiers teardown actually needs are fields of the
            # key itself. Read only those; never return the private key.
            if key_path and os.path.isfile(key_path):
                row["keyPresent"] = True
                try:
                    with open(key_path, encoding="utf-8") as fh:
                        key = json.load(fh)
                    row["projectId"] = key.get("project_id", "")
                    row["clientId"] = key.get("client_id", "")
                except (OSError, ValueError) as exc:
                    log.warning("unreadable key %s: %r", key_path, exc)
            if row["domain"] or row["keyPresent"]:
                out.append(row)
    return {"tenants": out}


@app.post("/api/v2/teardown/start")
async def teardown_start(body: StartTeardown, op: Operator = Depends(operator)):
    """Runs teardown_tenant.py detached -- same shape as full_setup_start,
    reversed. Only works where this process runs (needs a real browser and
    Xvfb), same caveat as full-setup."""
    if not body.project and not body.client_id:
        raise HTTPException(400, "need project, client_id, or both")
    in_use = await _off_loop(_key_in_use, body.project, body.client_id)
    if in_use:
        # The project delete is soft, but the delegation revoke is not -- and the
        # On file table fills this form with LIVE tenants' keys at one click.
        raise HTTPException(409, f"refusing: {in_use}. Remove that setup first "
                                 "(Identities -> Delete this setup); this page is for "
                                 "throwaway projects only")

    def _launch() -> tuple[bool, str]:
        admitted, admit_msg = job_admission.try_admit(op.account_id, "teardown")
        if not admitted:
            return False, admit_msg
        out = _teardown_state_path(op.account_id)
        partial = out + ".partial"
        progress = out + ".progress"
        argv = [PY, "teardown_tenant.py", "--admin", body.admin_email,
                "--progress-file", progress, "--json"]
        if body.project:
            argv += ["--project", body.project]
        if body.client_id:
            argv += ["--client-id", body.client_id]

        env = dict(os.environ)
        env["DWD_PASSWORD"] = body.admin_password
        with open(out, "w", encoding="utf-8") as fh:
            json.dump({"running": True}, fh)
        try:
            os.remove(progress)
        except OSError:
            pass
        with open(partial, "wb") as o, \
             open(os.path.join(os.path.dirname(out), "teardown.err"), "wb") as e:
            proc = subprocess.Popen(argv, cwd=HERE, stdout=o, stderr=e,
                                    stdin=subprocess.DEVNULL, env=env,
                                    start_new_session=True)

        def _wait_then_release() -> None:
            proc.wait()
            job_admission.release(op.account_id, "teardown")
        threading.Thread(target=_wait_then_release, daemon=True).start()
        return True, f"teardown started pid {proc.pid}"

    return await _gated(op, "teardown.start", body,
                        f"project={body.project} client_id={body.client_id}",
                        _launch, extra_check=require_superadmin)


@app.get("/api/v2/teardown/status")
async def teardown_status(op: Operator = Depends(operator)):
    # require_admin, not require_login: these keep the documented
    # X-Operator path working for an SSH-tunnel operator with no
    # SaaS account, while still refusing a caller presenting nothing
    # at all -- which is how the OAuth client id and this tenant's
    # granted scopes were readable from the public internet.
    require_reader(op)
    def _read() -> dict:
        running = any("teardown_tenant.py" in ln and "grep" not in ln
                      for ln in subprocess.run(
                          ["ps", "-eo", "args="], capture_output=True,
                          text=True).stdout.splitlines())
        out = _teardown_state_path(op.account_id)
        partial = out + ".partial"
        result = None
        for path in (partial, out):
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict) and "phases" in data:
                    result = data
            except (OSError, ValueError):
                continue

        progress_pct = progress_label = challenge = None
        if running:
            try:
                with open(out + ".progress", encoding="utf-8") as fh:
                    prog = json.load(fh)
                progress_pct = prog.get("pct")
                progress_label = prog.get("label")
                # A 2-Step prompt on the sign-in the run is blocked on. The
                # browser is headless, so this is the only place it can be
                # seen -- without it the phase just sits there until it
                # times out and reports "likely 2FA".
                challenge = prog.get("challenge") or None
            except (OSError, ValueError):
                pass
        return {"running": running, "result": result,
                "progressPct": progress_pct, "progressLabel": progress_label,
                "challenge": challenge}
    return await _off_loop(_read)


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


@app.post("/api/v2/setup/credentials")
async def upload_credentials(body: UploadCredentials, op: Operator = Depends(operator)):
    require_login(op)
    key = body.service_account_key
    if key.get("type") != "service_account":
        raise HTTPException(400, "that file's \"type\" is not \"service_account\" -- "
                                 "make sure you uploaded the key provision_gcp.py "
                                 "produced, not some other JSON file")
    missing = [f for f in _SA_KEY_REQUIRED_FIELDS if not key.get(f)]
    if missing:
        raise HTTPException(400, f"key is missing field(s): {', '.join(missing)}")

    def _save() -> tuple[bool, str]:
        key_dir = os.path.join(HERE, "keys", str(op.account_id))
        os.makedirs(key_dir, exist_ok=True)
        key_path = os.path.join(key_dir, f"{body.side}-sa.json")
        with open(key_path, "w", encoding="utf-8") as fh:
            json.dump(key, fh)
        os.chmod(key_path, 0o600)
        accounts_auth.update_tenant_config(
            op.account_id, body.side, domain=body.domain, sa_key_path=key_path)
        return True, key["client_id"]
    return await _gated(op, "setup.upload_credentials", body,
                        f"{body.side}:{body.domain}", _save)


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


@app.post("/api/v2/claims/acquire")
async def claims_acquire(body: ClaimBody, _: None = Depends(node_auth)):
    def _do() -> dict:
        claimed, reason = user_claims_mod._local_acquire(
            body.accountId, body.sourceUser, node=body.nodeId,
            services=body.services, lease_seconds=body.leaseSeconds,
            force=body.force)
        return {"claimed": claimed, "reason": reason}
    return await _off_loop(_do)


@app.post("/api/v2/claims/renew")
async def claims_renew(body: ClaimBody, _: None = Depends(node_auth)):
    def _do() -> dict:
        return {"renewed": user_claims_mod._local_renew(
            body.accountId, body.sourceUser, node=body.nodeId,
            lease_seconds=body.leaseSeconds)}
    return await _off_loop(_do)


@app.post("/api/v2/claims/finish")
async def claims_finish(body: ClaimBody, _: None = Depends(node_auth)):
    def _do() -> dict:
        user_claims_mod._local_finish(
            body.accountId, body.sourceUser, node=body.nodeId,
            status=body.status, detail=body.detail)
        return {"ok": True}
    return await _off_loop(_do)


@app.post("/api/v2/claims/release")
async def claims_release(body: ClaimBody, _: None = Depends(node_auth)):
    def _do() -> dict:
        user_claims_mod._local_release(
            body.accountId, body.sourceUser, node=body.nodeId)
        return {"ok": True}
    return await _off_loop(_do)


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


UNCOPYABLE = ("SKIPPED_UNEXPORTABLE", "SKIPPED_EXPORT_TOO_LARGE", "OVER_DAILY_CAP")


def _uncopyable(conn, limit: int = 200) -> tuple[int, list[dict]]:
    """Files Bitport could not move: no Google API could copy them (Sites, My Maps,
    Jamboards; a native over the export ceiling whose files.copy also failed), or one
    is bigger than an account's whole daily allowance and Google refused it, or nobody
    fresh was left today (OVER_DAILY_CAP). They need a person, so they are named, not
    only counted. Corpus-scoped like the skipped panel. The name is the record's first
    line (drive_engine._named); older records have none."""
    marks = ",".join("?" * len(UNCOPYABLE))
    scope = ("AND EXISTS (SELECT 1 FROM identity_map m WHERE m.source_email = a.source_user)")
    n = conn.execute(f"SELECT COUNT(*) c FROM audit_log a WHERE a.status IN ({marks}) "
                     f"AND a.item_type='file' {scope}", UNCOPYABLE).fetchone()["c"]
    rows = conn.execute(f"SELECT source_user, item_id, status, error_message FROM audit_log a "
                        f"WHERE a.status IN ({marks}) AND a.item_type='file' {scope} "
                        f"ORDER BY source_user, item_id LIMIT ?", (*UNCOPYABLE, limit)).fetchall()
    out = []
    for r in rows:
        msg = r["error_message"] or ""
        name, reason = (msg[len("file: "):].split("\n", 1) + [""])[:2] if msg.startswith("file: ") \
            else ("", msg)
        out.append({"user": r["source_user"], "sourceId": r["item_id"], "name": name,
                    "status": r["status"], "reason": reason[:300]})
    return n, out


# What only a person can move, by Google type, with what to do -- the scan counts them
# before a run (discovery's mime_histogram), so nobody meets them for the first time
# after one.
HAND_TYPES = {
    "application/vnd.google-apps.site": "site",
    "application/vnd.google-apps.map": "map",
    "application/vnd.google-apps.jam": "jam",
    "application/vnd.google-apps.form": "form",
}


def _hand_work(conn) -> dict:
    """From each mapped user's latest source scan: Sites, My Maps and Jamboards (no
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


@app.get("/api/v2/sharing")
async def sharing(account_id: int | None = None, kind: str | None = None, q: str = "",
                  limit: int = 200, offset: int = 0, format: str = "json",
                  op: Operator = Depends(operator)):
    """Every sharing grant the migration made for this account: inside the organisation, outside
    it, or anyone with the link -- totals, the outside people and domains ranked by files, and a
    page of grants (or all of them as CSV). The ledger only; no Google call."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    _require_account_access(aid, op)
    if kind is not None and kind not in ("external", "public", "internal", "domain"):
        raise HTTPException(400, "kind must be external, public, internal or domain")
    limit = max(1, min(int(limit), 1000))

    def _read():
        import sharing_report
        own = [(accounts_auth.get_tenant_config(aid, side) or {}).get("domain") for side in ("source", "target")]
        path = _ledger_path(aid)
        if not os.path.isfile(path):
            return None
        with cpdb.ro(path) as conn:
            if format == "csv":
                return sharing_report.to_csv(conn, own, kind=kind, q=q)
            return {"accountId": aid, "domains": [d for d in own if d],
                    **sharing_report.report(conn, own, kind=kind, q=q, limit=limit, offset=max(0, int(offset)))}
    data = await _off_loop(_read)
    if data is None:
        raise HTTPException(404, "this migration has no ledger yet")
    if format == "csv":
        return PlainTextResponse(data, media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="sharing-{aid}-{kind or "all"}.csv"'})
    return data


@app.get("/api/v2/migration-map")
async def migration_map_view(account_id: int | None = None, op: Operator = Depends(operator)):
    """Who is in the move, what each person brings, what is shared and through whom, and what waits on whom
    (migration_map.py). The ledger and the sign-in folder only; no Google call."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    _require_account_access(aid, op)

    def _read():
        import migration_map
        from config import Settings
        s = Settings(account_id=aid)
        path = _ledger_path(aid)
        if not os.path.isfile(path):
            return None
        with cpdb.ro(path) as conn:
            return {"accountId": aid, **migration_map.build(conn, s.source_domain, s.source_auth == "user",
                                                            s.user_token_dir)}
    data = await _off_loop(_read)
    if data is None:
        raise HTTPException(404, "this migration has no ledger yet")
    return data


@app.get("/api/v2/mail-links")
async def mail_links(account_id: int | None = None, status: str | None = None, q: str = "",
                     limit: int = 200, offset: int = 0, format: str = "json",
                     op: Operator = Depends(operator)):
    """Drive links in this account's mail that could not be repointed (no copy on the target), with
    what the source answers for each file -- the list behind the scan's "N links answer 404" count.
    Written by mail_dead_links.py; read from the ledger only."""
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    _require_account_access(aid, op)
    if status is not None and status not in ("NOT_FOUND", "NO_ACCESS", "OUTSIDE", "NOT_MIGRATED", "OTHER"):
        raise HTTPException(400, "status must be NOT_FOUND, NO_ACCESS, OUTSIDE, NOT_MIGRATED or OTHER")
    limit = max(1, min(int(limit), 1000))

    def _read():
        import csv
        import io
        import mail_dead_links
        path = _ledger_path(aid)
        if not os.path.isfile(path):
            return None
        with cpdb.ro(path) as conn:
            if format != "csv":
                return {"accountId": aid, **mail_dead_links.report(conn, status=status, q=q, limit=limit,
                                                                    offset=max(0, int(offset)))}
            out = io.StringIO()
            w = csv.writer(out)
            w.writerow(["user", "status", "emails", "fileId", "detail", "exampleMessage", "sourceUrl"])
            for r in mail_dead_links.report(conn, status=status, q=q, limit=10 ** 9)["links"]:
                w.writerow([r["user"], r["status"], r["emails"], r["fileId"], r["detail"],
                            r["exampleMessage"], r["sourceUrl"]])
            return out.getvalue()
    data = await _off_loop(_read)
    if data is None:
        raise HTTPException(404, "this migration has no ledger yet")
    if format == "csv":
        return PlainTextResponse(data, media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="mail-links-{aid}.csv"'})
    return data


@app.get("/api/v2/owed-grants")
async def owed_grants(op: Operator = Depends(operator)):
    """Shares waiting for a colleague's target account, per migration this caller may
    see -- for the header's notifications. A run for a few users shares their files
    with colleagues who are not on the target yet; those shares are owed, and
    repair.reapply_owed_grants grants them once the colleagues are migrated."""
    require_login(op)

    def _read() -> dict:
        from config import OWED_GRANT
        accounts = (accounts_auth.list_accounts() if op.is_superadmin
                    else [a for a in [accounts_auth.get_account(op.account_id)] if a])
        out = []
        for acct in accounts:
            aid = acct["id"]
            domain = ((accounts_auth.get_tenant_config(aid, "target") or {}).get("domain") or "").lower()
            try:
                path = _ledger_path(aid)
            except (ValueError, KeyError, OSError):
                continue
            if not domain or not os.path.isfile(path):
                continue
            try:
                with cpdb.ro(path) as conn:
                    rows = conn.execute(
                        "SELECT item_id FROM audit_log WHERE status IN (?,?) AND item_type='acl'",
                        (OWED_GRANT, "SKIPPED_GRANTEE_NOT_ON_GOOGLE")).fetchall()
                    stuck, named = _uncopyable(conn, limit=3)
            except Exception:      # noqa: BLE001 - a ledger without the table owes nothing
                logging.getLogger(__name__).debug("ignored an error", exc_info=True)
                continue
            who = [r["item_id"].partition(":")[2].lower() for r in rows]
            who = [w for w in who if w.endswith("@" + domain)]
            if who or stuck:
                out.append({"accountId": aid,
                            "accountName": acct.get("name") or acct.get("email") or f"#{aid}",
                            "targetDomain": domain,
                            "shares": len(who), "colleagues": len(set(who)),
                            "examples": sorted(set(who))[:3],
                            # Files no Google API can copy: recreated by hand, so the
                            # header says so rather than leaving it to a skip count.
                            "uncopyable": stuck,
                            "uncopyableExamples": [x["name"] or x["sourceId"] for x in named]})
        return {"migrations": out}

    return await _off_loop(_read)


@app.get("/api/v2/migrations")
async def list_migrations(op: Operator = Depends(operator)):
    """Every tenant pair this caller may see, with live progress.

    One row per ACCOUNT, because that is what a tenant pair is here: an
    account owns exactly one source and one target. A superadmin sees all of
    them, which is the whole point of running several at once; anyone else
    sees their own and nothing about anybody else's.
    """
    require_login(op)

    def _read() -> dict:
        if op.is_superadmin:
            accounts = accounts_auth.list_accounts()
        else:
            accounts = [dict(a) for a in map(accounts_auth.get_account,
                                             [op.login_id, *accounts_auth.owned_migrations(op.login_id)])
                        if a]

        active = {}
        for row in job_admission.list_active():
            active.setdefault(row.get("account_id"), []).append(row)

        out = []
        for acct in accounts:
            aid = acct["id"]
            src = accounts_auth.get_tenant_config(aid, "source") or {}
            tgt = accounts_auth.get_tenant_config(aid, "target") or {}
            if not src.get("domain") and not tgt.get("domain") and acct.get("owner_id") is None:
                # A login that has never set up a tenant is not a migration (one it
                # opened for a migration is, before anything is set up in it).
                continue
            jobs = active.get(aid, [])
            out.append({
                "accountId": aid,
                "accountName": acct.get("name") or acct.get("email") or f"#{aid}",
                "ownerId": acct.get("owner_id"),
                "sourceDomain": src.get("domain") or "",
                "targetDomain": tgt.get("domain") or "",
                "running": bool(jobs),
                "jobs": [j.get("job_name") for j in jobs],
                "progress": _migration_progress(aid),
            })
        return {"migrations": out,
                "maxConcurrent": job_admission.MAX_CONCURRENT_TENANT_JOBS,
                "activeTotal": len(job_admission.list_active())}

    return await _off_loop(_read)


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
    from config import Settings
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


@app.get("/api/v2/tests")
async def test_report_latest(op: Operator = Depends(operator)):
    """The last suite run: totals, per-file breakdown, and what failed.

    Operator-only. The report names source files and carries assertion text
    from a private codebase, which is not something a tenant's own account
    should be able to read.
    """
    require_login(op)
    if not op.is_superadmin:
        raise HTTPException(403, "the test report is operator-only")

    def _read() -> dict:
        import test_report
        report = test_report.load()
        if report is None:
            return {"ok": False, "neverRun": True,
                    "detail": "the suite has not been run on this host yet"}
        report["neverRun"] = False
        # job_name, not name -- see the metrics endpoint. This reported a
        # live test run as finished for as long as it ran.
        report["running"] = bool([j for j in job_admission.list_active()
                                  if j.get("job_name") == "tests"])
        return report

    return await _off_loop(_read)


@app.post("/api/v2/tests/run")
async def test_report_run(body: WriteAction, op: Operator = Depends(operator)):
    """Kick off a suite run in the background.

    Not awaited: the suite takes about three minutes, which is longer than
    any sensible request timeout, and a page that hangs for three minutes
    reads as broken rather than busy. The GET above reports progress.
    """
    require_login(op)
    if not op.is_superadmin:
        raise HTTPException(403, "the test report is operator-only")
    if not body.reason.strip():
        raise HTTPException(400, "a reason is required")

    # job_name, not name: this guard never fired, so a second suite could be
    # launched on top of one already running.
    if [j for j in job_admission.list_active()
            if j.get("job_name") == "tests"]:
        return {"ok": False, "detail": "a test run is already in progress"}

    def _go() -> None:
        try:
            import test_report
            test_report.run()
        except Exception as exc:      # noqa: BLE001 - never kill the server
            log.warning("test run failed: %s", exc)

    await _off_loop(cpdb.begin_action, op.name, op.role, "tests.run",
                    body.reason, "suite", body.model_dump(), None,
                    op.account_id)
    threading.Thread(target=_go, name="test-run", daemon=True).start()
    return {"ok": True, "detail": "test run started; it takes about 3 minutes"}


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


@app.get("/api/v2/repair/{account_id}")
async def repair_survey(account_id: int, op: Operator = Depends(operator)):
    """What the failure count is actually made of, and what can be fixed."""
    require_login(op)
    _require_account_access(account_id, op)

    def _read() -> dict:
        from config import Settings
        out = {"accountId": account_id, "total": 0, "families": [],
               "unclassified": 0, "error": ""}
        try:
            path = Settings(account_id=account_id).db_path
        except (ValueError, KeyError, OSError) as exc:
            out["error"] = str(exc)[:200]
            return out
        if not path or not os.path.isfile(path):
            out["error"] = "this account has no migration ledger yet"
            return out
        with cpdb.ro(path) as conn:
            d = _ro_ledger(conn)
            return _repair_payload(d, account_id)

    return await _off_loop(_read)


@app.post("/api/v2/repair/{account_id}")
async def repair_apply(account_id: int, body: WriteAction,
                       op: Operator = Depends(operator)):
    """Fix what can be fixed without guessing.

    Backgrounded: the ACL reconcile is one list call per affected file and
    takes minutes on a large ledger, which is longer than any request should
    hold open.
    """
    require_login(op)
    _require_account_access(account_id, op)
    if [j for j in job_admission.list_active()
            if j.get("account_id") == account_id]:
        return {"ok": False,
                "detail": "a migration is running on this tenant; repair runs "
                          "automatically when it finishes"}
    ok, detail = await _off_loop(_start_repair, account_id, body.reason,
                                 actor=op.name, role=op.role)
    return {"ok": ok, "detail": detail}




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
        src = ensure_apis.ensure(st, "source", do_enable=False)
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
    from config import Settings
    return Settings(account_id=account_id)


def _job_log_tail(account_id: int, names=("migrate", "delta")) -> list[str]:
    """The end of the newest migration log for an account."""
    return _job_log_lines(account_id, names, 65536)[-200:]


@app.get("/api/v2/reports")
async def run_reports(account_id: int | None = None, op: Operator = Depends(operator)):
    """Saved reports, newest first: the account's own, or -- for a superadmin
    who has not named one -- every account's, each labelled with its accountId."""
    require_login(op)
    import run_report
    if op.is_superadmin and not account_id:
        return {"accountId": _account_in_context(op) or 0, "scope": "all",
                "reports": await _off_loop(run_report.list_all_reports), "error": ""}
    aid = _reports_account(op, account_id)
    if not aid:
        return {"accountId": 0, "scope": "account", "reports": [], "error": "no account in context"}
    def _this_pair() -> list[dict]:
        # Only this account's CURRENT pair: a previous pair's reports (kept on disk) put
        # "latest FAIL" over a pair that had not run yet.
        from config import Settings
        st = Settings(account_id=aid)
        pair = ((st.source_domain or "").lower(), (st.target_domain or "").lower())
        if not all(pair):
            return run_report.list_reports(aid)
        return [r for r in run_report.list_reports(aid)
                if ((r.get("tenants") or {}).get("source") or "").lower() == pair[0]
                and ((r.get("tenants") or {}).get("target") or "").lower() == pair[1]]
    return {"accountId": aid, "scope": "account",
            "reports": await _off_loop(_this_pair), "error": ""}


@app.post("/api/v2/reports/generate")
async def generate_run_report(body: GenerateReportRequest, op: Operator = Depends(operator)):
    """Build, judge and save a report from the ledger as it stands now.

    Read-only against the ledger (a migration may be writing to it), so it is
    safe to press mid-run: the report says what the ledger holds at this moment.
    """
    require_login(op)
    aid = _reports_account(op, body.account_id)
    if not aid:
        raise HTTPException(400, "no account in context")
    if body.kind not in ("migration", "seed"):
        raise HTTPException(400, "kind must be migration or seed")

    def _go() -> dict:
        import run_report
        st = _report_settings(aid)
        if body.kind == "seed":
            # No ledger: a seed's evidence is its own transcript.
            return run_report.generate(None, st, aid, kind="seed",
                                       transcript=_job_log_lines(aid, ("seed",)))
        path = st.db_path
        if not path or not os.path.isfile(path):
            raise HTTPException(404, "this account has no migration ledger yet -- open its "
                                    "migration under Migrations and generate the report there")
        with cpdb.ro(path) as conn:
            d = _ro_ledger(conn)
            # The account's latest finished migration, as the automatic report has it:
            # without it a report had no exit code or job timing, and "did the run
            # complete" (required) read unknown -- UNVERIFIED however clean the run.
            import run_watch
            last = next((r for r in run_watch.list_runs(aid, limit=5000)
                         if r["jobName"] in run_watch.MIGRATION_JOBS and r.get("finishedAt")), None)
            run = ({"returnCode": last["rc"], "startedAt": last["startedAt"],
                    "finishedAt": last["finishedAt"], "name": last["jobName"]} if last else None)
            return run_report.generate(d, st, aid, kind=body.kind, run=run,
                                       transcript=_job_log_tail(aid))
    return await _off_loop(_go)


def _report_or_404(op: Operator, account_id: int | None, run_id: str):
    aid = _reports_account(op, account_id)
    import run_report
    try:
        return aid, run_report, run_report.report_file(aid, run_id, "json")
    except ValueError:
        raise HTTPException(404, "no such report")


@app.post("/api/v2/reports/tally")
async def start_tally(body: StartTally, op: Operator = Depends(operator)):
    """Run the tally as a job. It reads both tenants' APIs for every mapped
    user, so it takes a slot like a migration does, and queues if the box is
    full -- a tally beside a migration would halve both."""
    account_id = _resolve_account(body, op)
    argv = [PY, "main.py"] + _account_argv(account_id) + ["tally", "--sample-users", str(body.sample_users)]
    if body.counts_only:
        argv.append("--counts-only")
    for u in body.users:
        argv += ["--user", u]
    target = ",".join(body.users) if body.users else "ALL"
    return await _gated(op, "report.tally", body, target,
                        lambda: _run_admitted(argv, account_id, "tally"))


@app.get("/api/v2/reports/{run_id}")
async def run_report_json(run_id: str, account_id: int | None = None,
                          op: Operator = Depends(operator)):
    require_login(op)
    aid, rr, _ = _report_or_404(op, account_id, run_id)
    rep = await _off_loop(rr.load_report, aid, run_id)
    if rep is None:
        raise HTTPException(404, "no such report")
    return rep


@app.get("/api/v2/reports/{run_id}/pdf")
async def run_report_pdf(run_id: str, audience: str = "human", account_id: int | None = None,
                         op: Operator = Depends(operator)):
    """The report as a PDF, for a person (`human`) or for Claude Code (`claude`)."""
    require_login(op)
    if audience not in ("human", "claude"):
        raise HTTPException(400, "audience must be human or claude")
    aid = _reports_account(op, account_id)
    import run_report
    try:
        path = run_report.report_file(aid, run_id, f"{audience}.pdf")
    except ValueError:
        raise HTTPException(404, "no such report")
    if not os.path.isfile(path):
        raise HTTPException(404, "that report has no PDF (regenerate it)")
    return FileResponse(path, media_type="application/pdf",
                        filename=f"{run_id}-{audience}.pdf", content_disposition_type="attachment")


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


@app.get("/api/v2/incidents")
async def run_incidents(status: str | None = None, op: Operator = Depends(operator)):
    """Open problems, newest first. An ordinary account sees its own; a
    superadmin sees everyone's."""
    require_login(op)
    import run_watch
    if not op.is_superadmin and not op.account_id:
        return {"incidents": []}
    account = None if op.is_superadmin else op.account_id
    return {"incidents": await _off_loop(run_watch.list_incidents, status or None, account)}


@app.get("/api/v2/incidents/{incident_id}/brief")
async def run_incident_brief(incident_id: int, op: Operator = Depends(operator)):
    """The hand-off, as plain text: paste it into Claude Code as it is."""
    require_login(op)
    import run_watch
    _incident_for(op, incident_id)
    text = await _off_loop(run_watch.read_brief, incident_id)
    if text is None:
        raise HTTPException(404, "this incident has no brief")
    return PlainTextResponse(text)


@app.post("/api/v2/incidents/{incident_id}/status")
async def set_run_incident_status(incident_id: int, body: IncidentStatusRequest,
                                  op: Operator = Depends(operator)):
    require_login(op)
    import run_watch
    _incident_for(op, incident_id)
    if body.status not in ("open", "acknowledged", "resolved"):
        raise HTTPException(400, "status must be open, acknowledged or resolved")
    await _off_loop(run_watch.set_status, incident_id, body.status, body.note[:500])
    return {"ok": True}


@app.get("/api/v2/metrics")
async def metrics_for_me(history: int = 60, users: str = "", since: str = "",
                         op: Operator = Depends(operator)):
    """Metrics without having to name an account.

    The page is reached from the sidebar, where there is no migration in
    context. A tenant has exactly one account; an operator gets whichever
    migration is actually running, falling back to their own, because the
    running one is what a sidebar click means when anything is running.
    """
    require_login(op)
    # job_name, not name: list_active has never returned a "name" key, so
    # the original check matched nothing and a superadmin silently got their
    # own empty account -- the Performance page read "no metrics recorded
    # yet" throughout a live run. Shared with the other sidebar pages now.
    account_id = _account_in_context(op)
    if not account_id:
        return {"accountId": 0, "latest": None, "operations": [],
                "limiters": {}, "history": [],
                "error": "no account in context and no migration running"}
    return await migration_metrics(account_id, history=history, users=users, since=since, op=op)


@app.get("/api/v2/metrics/{account_id}/runs")
async def metrics_runs(account_id: int, op: Operator = Depends(operator)):
    """Each run's kept numbers (run_metric_summary), newest first, labelled with
    the domains it ran between -- the Metrics page's run cards."""
    require_login(op)
    _require_account_access(account_id, op)

    def _read() -> list[dict]:
        path = _account_db_path(account_id)
        if not path or not os.path.isfile(path):
            return []
        from db import MigrationDB
        db = MigrationDB(path)
        try:
            return db.run_summaries()
        finally:
            db.close()
    return {"accountId": account_id, "runs": await _off_loop(_read)}


@app.get("/api/v2/metrics/{account_id}")
async def migration_metrics(account_id: int, history: int = 60, users: str = "",
                            since: str = "", op: Operator = Depends(operator)):
    """Per-operation latency, throughput and limiter state for one tenant.

    Read from the ledger, not from this process. Metrics are recorded by the
    migrating process; api_server issues no Drive calls, so its own
    METRICS.snapshot() is an empty reservoir -- which webui_spa was
    nonetheless rendering as the run's performance.
    """
    require_login(op)
    _require_account_access(account_id, op)
    # A run's own scope: its users, since it started. Without them every figure is
    # the whole ledger -- every run, every user -- which a one-user run's detail
    # showed as its own (1.6M items "expected", other users' shares and mail).
    run_users = [u.strip().lower() for u in users.split(",") if u.strip()]
    run_since = since.strip() or "0000"

    def _read() -> dict:
        # Settings(account_id=...).db_path, matching every other endpoint
        # that opens a tenant ledger. An invented accounts_auth helper here
        # imported fine, type-checked fine, and 500'd on the first real
        # request -- module attributes resolve at call time, so nothing short
        # of calling it would have said so.
        from config import Settings
        out = {"accountId": account_id, "latest": None, "history": [],
               "operations": [], "limiters": {}, "error": ""}
        try:
            path = Settings(account_id=account_id).db_path
        except (ValueError, KeyError, OSError) as exc:
            # Deliberately NOT `except Exception`.
            #
            # Settings raises ValueError for an account with no
            # tenant_configs rows, which is a state to explain on the page
            # rather than a server error. But a broad except here also
            # swallows AttributeError and NameError -- and this endpoint
            # shipped calling an accounts_auth helper that does not exist,
            # which a broad except would have rendered as a tidy "error"
            # string forever instead of the 500 that got it fixed within the
            # hour. The test written to catch that bug passed with it
            # reintroduced, which is how this was noticed.
            out["error"] = str(exc)[:200]
            return out
        if not path or not os.path.isfile(path):
            out["error"] = "this account has no migration ledger yet"
            return out
        try:
            with cpdb.ro(path) as conn:
                rows = conn.execute(
                    "SELECT recorded_at, payload FROM run_metrics "
                    "ORDER BY id DESC LIMIT ?",
                    (max(1, min(int(history), 240)),)).fetchall()
        except Exception as exc:      # noqa: BLE001
            out["error"] = f"no metrics recorded yet ({str(exc)[:120]})"
            return out
        samples = []
        for r in rows:
            try:
                payload = json.loads(r["payload"])
            except ValueError:
                continue
            payload["recordedAt"] = r["recorded_at"]
            samples.append(payload)
        if not samples:
            out["error"] = ("no metrics recorded yet -- they are written "
                            "every 15s while a migration runs")
            return out
        samples = _this_run(samples)

        from migration_progress import reporting_process
        latest = reporting_process(samples)
        out["metricsScope"] = "busiest fresh reporting process; item totals include all processes"
        out["latest"] = {
            "recordedAt": latest.get("recordedAt"),
            "elapsedSec": latest.get("elapsed_sec", 0),
            "calls": latest.get("calls", 0),
            "workers": latest.get("workers", 0),
            "requestsPerSec": latest.get("requests_per_sec", 0),
            "requestsPerSecPerWorker": latest.get(
                "requests_per_sec_per_worker", 0),
            "p50": latest.get("p50", 0),
            "p95": latest.get("p95", 0),
            "p99": latest.get("p99", 0),
            "retries": latest.get("retries", 0),
            "failures": latest.get("failures", 0),
        }
        # Per-operation, slowest first: which call is costing the run is the
        # question this page exists to answer, and an alphabetical list of
        # fourteen labels does not answer it.
        per_label = latest.get("by_label") or {}
        out["operations"] = sorted(
            [{"label": k, **v} for k, v in per_label.items()],
            key=lambda o: -(o.get("p95") or 0))
        out["limiters"] = latest.get("limiters") or {}
        out["inheritedAcls"] = latest.get("inheritedAcls") or {}

        # Everything else the tool measures. The API-latency snapshot above
        # is one family of metric; a page called "Metrics" that showed only
        # that would be hiding volume, transfer and capacity, which are the
        # numbers most people actually came to read.
        try:
            with cpdb.ro(path) as conn:
                # Not `FROM audit_counts`, for two measured reasons.
                #
                # Speed: that view groups by source_user as well, so this
                # consumer -- which does not want a per-user breakdown --
                # pays for a 1.27M-row intermediate grouping and then
                # re-aggregates it. Measured on a real ledger: 4.17s via the
                # view, 0.18s this way, byte-identical output. 4s per poll is
                # what made this page refresh on a 10s timer instead of
                # live.
                #
                # Availability: a VIEW only appears when something opens the
                # ledger READ-WRITE, and this server reads read-only. Account
                # 66 had 1,270,474 audit rows and no audit_counts view, so
                # the query threw "no such table", the except below swallowed
                # it into volumeError, and the Metrics page showed an empty
                # volume table -- every metric recorded, none displayed.
                # Reading the base tables cannot go missing that way.
                #
                # audit_rollup is still unioned in: pruned users' counts live
                # only there, and dropping it would report a finished user as
                # having migrated nothing.
                qs = ",".join("?" * len(run_users))
                scoped = (f" AND source_user IN ({qs}) AND timestamp >= ?" if run_users else "")
                scope_args = (*run_users, run_since) if run_users else ()
                # Service-level notes (item_type drive/gmail/...: "this user failed
                # to start, later migrated") are not items; as an item type they drew
                # a whole bar of "skipped" labelled drive.
                not_items = "('drive','gmail','chat','contacts','tasks')"
                out["volume"] = [
                    {"itemType": r["item_type"], "status": r["status"],
                     "count": r["n"]}
                    for r in (conn.execute(
                        "SELECT item_type, status, COUNT(*) n FROM audit_log "
                        f"WHERE item_type NOT IN {not_items}{scoped} "
                        "GROUP BY item_type, status ORDER BY n DESC", scope_args)
                        if run_users else conn.execute(
                        "SELECT item_type, status, SUM(n) n FROM ("
                        "  SELECT item_type, status, COUNT(*) n FROM audit_log"
                        "   GROUP BY item_type, status"
                        "  UNION ALL"
                        "  SELECT item_type, status, n FROM audit_rollup"
                        f") WHERE item_type NOT IN {not_items} "
                        "GROUP BY item_type, status ORDER BY n DESC"))]
                # audit_log OUTLIVES id_mapping: wipe_target clears the
                # mappings and deliberately keeps the history, so this table
                # accumulates every generation this ledger has ever seen
                # while id_mapping holds only the current one. Live that is
                # 400 distinct source_users against 200 in identity_map, and
                # the two numbers for "messages migrated" came out 42x apart
                # -- 353,041 here beside 8,360 on the Final Report, which
                # counts only mapped users. Both were right and neither said
                # which question it was answering, so the pair read as
                # corruption.
                #
                # Counted here rather than explained in a tooltip: a UI can
                # only label the difference if the payload states it.
                orphan = conn.execute(
                    "SELECT COUNT(*) n FROM audit_log a WHERE NOT EXISTS ("
                    "  SELECT 1 FROM identity_map m"
                    "   WHERE m.source_email = a.source_user)").fetchone()
                out["volumeScope"] = {
                    "counts": (f"this run: {len(run_users)} user(s) since {run_since}" if run_users
                               else "every generation recorded in this ledger"),
                    "unmappedRows": orphan["n"] if orphan else 0,
                    "note": ("rows whose source user is no longer in "
                             "identity_map -- earlier tenant generations kept "
                             "on purpose by a target wipe"),
                }
                # Throughput the ledger can answer even when nothing is
                # running. `history` above is API latency written by the
                # migrating process, so it freezes the moment a run ends and
                # a finished migration shows a snapshot forever. These come
                # from the audit rows themselves, so they stay true.
                #
                # Cached: the by-day grouping is a full scan of audit_log
                # (1.83s over 1.27M rows here) and this endpoint is polled.
                # Daily buckets change slowly by definition, so a minute of
                # staleness costs nothing and a scan per poll costs a lot.
                out["throughput"] = _THROUGHPUT_CACHE.get(
                    ("throughput", account_id),
                    lambda: _throughput(conn))
                out["mappings"] = [
                    {"type": r["type"], "count": r["n"]}
                    for r in conn.execute(
                        "SELECT type, COUNT(*) n FROM id_mapping "
                        + (f"WHERE source_user IN ({qs}) " if run_users else "")
                        + "GROUP BY type ORDER BY n DESC", tuple(run_users))]
                if run_users:
                    # The expected total is these users' discovery, done is what
                    # they have reached -- not the account's.
                    # Each user's latest scan only, as _throughput does: a rescan is a
                    # second row, and summing both doubled the expected total.
                    exp = conn.execute(
                        "SELECT COALESCE(SUM(COALESCE(d.file_count,0) + COALESCE(d.folder_count,0) "
                        "+ COALESCE(d.messages_total,0)),0) n, COALESCE(SUM(d.total_bytes),0) b "
                        "FROM discovery d JOIN (SELECT source_user, MAX(scanned_at) ts FROM discovery "
                        f"WHERE source_user IN ({qs}) GROUP BY source_user) x "
                        "ON d.source_user=x.source_user AND d.scanned_at=x.ts",
                        tuple(run_users)).fetchone()
                    reached = conn.execute(
                        "SELECT COUNT(*) n FROM audit_log WHERE item_type IN ('file','folder','message') "
                        f"AND (status='SUCCESS' OR status LIKE 'SKIPPED%') AND source_user IN ({qs})",
                        tuple(run_users)).fetchone()["n"]
                    moved = conn.execute(
                        "SELECT COALESCE(SUM(bytes_moved),0) b FROM audit_log "
                        f"WHERE source_user IN ({qs})", tuple(run_users)).fetchone()["b"]
                    out["throughput"] = {**(out.get("throughput") or {}),
                                         "expectedItems": exp["n"],
                                         "remainingItems": max(0, exp["n"] - reached),
                                         "bytesMovedTotal": moved, "expectedBytes": exp["b"],
                                         "remainingBytes": max(0, exp["b"] - moved) if exp["b"] else 0}
                out["movement"] = _movement(conn, account_id, run_users, qs)
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='mail_count_checks'").fetchone():
                    counts = conn.execute("SELECT report FROM mail_count_checks ORDER BY checked_at DESC LIMIT 1").fetchone()
                    if counts:
                        out["mailCountCheck"] = json.loads(counts[0])
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='mail_link_scans'").fetchone():
                    # The latest scan per user: search-first or exhaustive, what it read.
                    out["mailLinkScans"] = [{"source": r[0], **json.loads(r[1])} for r in conn.execute(
                        "SELECT source_user, report FROM mail_link_scans s WHERE started_at = "
                        "(SELECT MAX(started_at) FROM mail_link_scans WHERE source_user=s.source_user) "
                        "ORDER BY source_user").fetchall()]
                # Same grouped-by-cause failures the Migrations detail page already shows
                # as a table (see _migration_detail, same query) -- reused here for the
                # Metrics page's pie chart, so both name the same causes the same way and
                # neither invents its own idea of what a "cause" is. Corpus-scoped for the
                # same reason as itemsFailed there: a previous run's deleted users must not
                # count against this one.
                out["failures"] = _group_failures(conn.execute(
                    "SELECT item_type, error_message, source_user, "
                    "       COUNT(*) AS n "
                    "FROM audit_log a WHERE a.status LIKE 'FAILED%' "
                    "AND EXISTS (SELECT 1 FROM identity_map m "
                    "            WHERE m.source_email = a.source_user) "
                    + (f"AND a.source_user IN ({qs}) AND a.timestamp >= ? " if run_users else "")
                    + "GROUP BY item_type, error_message, source_user "
                    "LIMIT 200000", scope_args))
                row = conn.execute(
                    "SELECT COALESCE(SUM(bytes_sent),0) b FROM upload_ledger "
                    "WHERE day_utc >= strftime('%Y-%m-%dT%H', 'now', '-24 hours')").fetchone()
                out["transfer"] = {
                    "bytesToday": row["b"] if row else 0,
                    # The daily cap is Google's, per target account, and the
                    # guard that enforces it is the reason a run can stop
                    # mid-way for a reason unrelated to anything failing.
                    "dailyCapBytes": 750 * 1024 ** 3,
                }
        except Exception as exc:      # noqa: BLE001 - a partial page beats none
            out["volumeError"] = str(exc)[:160]

        try:
            import resources as _res
            r = _res.probe()
            rec = _res.recommend(r)
            out["host"] = {
                "cores": r.cpu_logical,
                "ramTotalGb": round(r.ram_total_gb, 1),
                "ramUsableGb": round(r.ram_usable_gb, 1),
                "swapFraction": round(r.swap_fraction, 3),
                "underMemoryPressure": bool(r.under_memory_pressure),
                "userWorkers": rec["user_workers"],
                "seedWorkers": rec["seed_workers"],
                "mbPerWorker": _res.MB_PER_WORKER,
                "reason": rec["reason"],
            }
        except Exception as exc:      # noqa: BLE001
            out["hostError"] = str(exc)[:160]
        # Oldest first for plotting. p50/p99/calls/retries were already being
        # written to every run_metrics row (see `latest` above) and simply
        # never projected into history -- widening this costs nothing extra,
        # no new write, no schema change, and is what lets the frontend plot
        # percentile spread and normalized retry/failure RATES over time
        # instead of only p95 and raw failure counts.
        out["history"] = [
            {"recordedAt": s.get("recordedAt"),
             "requestsPerSec": s.get("requests_per_sec", 0),
             "p50": s.get("p50", 0),
             "p95": s.get("p95", 0),
             "p99": s.get("p99", 0),
             "calls": s.get("calls", 0),
             "retries": s.get("retries", 0),
             "refused": s.get("refused", 0),
             "failures": s.get("failures", 0)}
            for s in reversed(samples)]
        out["limiterHistory"] = _limiter_history(samples)
        return out

    return await _off_loop(
        lambda: _DETAIL_CACHE.get(("metrics", account_id, history, tuple(run_users), run_since), _read))


@app.get("/api/v2/migrations/{account_id}")
async def migration_detail(account_id: int, op: Operator = Depends(operator)):
    """One tenant pair in full: what moved, what failed, and why.

    Failures are grouped by REASON rather than listed per item. A migration
    that fails 50 contacts fails them for one cause, and a scrolling list of
    fifty identical HTTP 400s hides that -- the count and one example are
    what an operator acts on. The affected users are named for each cause,
    because "which mailboxes are affected" is the next question every time.
    """
    require_login(op)
    _require_account_access(account_id, op)

    def _read() -> dict:
        src = accounts_auth.get_tenant_config(account_id, "source") or {}
        tgt = accounts_auth.get_tenant_config(account_id, "target") or {}
        # Filtered, not just listed. The slot is released by a daemon thread
        # in this process; restarting the server kills that thread while the
        # job it was watching carries on, so a finished delta sat in the
        # table with Repair disabled behind "runs when the migration
        # finishes". Deleting belongs on the write path -- a read says what
        # is true now and leaves the table alone.
        _jobs_here = [j for j in job_admission.list_active()
                      if j.get("account_id") == account_id
                      and job_admission.is_live(j)]
        out = {
            "accountId": account_id,
            "sourceDomain": src.get("domain") or "",
            "targetDomain": tgt.get("domain") or "",
            "progress": _migration_progress(account_id),
            # Only for a live ORDERED run: which pass the counts below belong to.
            "run": _run_pass(account_id),
            # Declared up here so the payload has ONE shape regardless of
            # whether this account has a ledger yet. The endpoint returns
            # early for an unconfigured account, and a client that has to
            # branch on which keys exist will eventually branch wrong.
            "items": [], "failures": [], "failedUsers": [], "users": [],
            "skipped": [], "uncopyable": [], "uncopyableCount": 0, "handWork": None,
            "relink": [], "repair": None, "moves": None,
            "running": bool(_jobs_here),
            # What a launch is refused over: a verify or tally only reads the ledger,
            # and admission lets a migration start beside one.
            "writing": any(j.get("job_name") not in _READ_ONLY_JOBS for j in _jobs_here),
            # Which job, and since when. A bare boolean could not tell a
            # delta from a full migration, so pressing Run delta changed
            # nothing visible on the page: it moves the same counters a
            # finished migration already left sitting there, and a pass that
            # ended in one second never appeared at all.
            "activeJobs": [{"jobName": j.get("job_name") or "job",
                            "startedAt": j.get("started_at"),
                            "pid": j.get("pid")}
                           for j in _jobs_here],
            "error": "",
        }
        try:
            from config import Settings
            path = Settings(account_id=account_id).db_path
        except Exception as exc:      # noqa: BLE001
            out["error"] = str(exc)[:200]
            return out
        if not os.path.isfile(path):
            out["error"] = "this account has no migration ledger yet"
            return out

        try:
            with cpdb.ro(path) as conn:
                out["items"] = [
                    {"type": r["type"], "count": r["n"]}
                    for r in conn.execute(
                        "SELECT type, COUNT(*) n FROM id_mapping "
                        "GROUP BY type ORDER BY n DESC")]

                # Grouped by NORMALISED cause, in Python rather than SQL.
                #
                # Grouping on the raw message's first 120 characters was
                # useless: that window is mostly URL, and every Drive error
                # carries its own file id, so ONE cause became thousands of
                # groups of a few rows each -- a screen full of identical
                # "200 · acl" lines that hid the single reason behind them.
                # Stripping ids and URLs first is what turns 127,852 rows
                # into the two causes actually behind them.
                # Collapsed in SQL before it reaches Python. Identical raw
                # messages are extremely common -- 271,330 failed rows over
                # 12,198 distinct (type, message) pairs live -- and every
                # duplicate used to pay for its own pair of regex
                # substitutions in _group_failures.
                # Corpus-scoped, matching itemsFailed: a previous run's
                # deleted users must not appear as this run's failures.
                out["failures"] = _group_failures(conn.execute(
                    "SELECT item_type, error_message, source_user, "
                    "       COUNT(*) AS n "
                    "FROM audit_log a WHERE a.status LIKE 'FAILED%' "
                    "AND EXISTS (SELECT 1 FROM identity_map m "
                    "            WHERE m.source_email = a.source_user) "
                    "GROUP BY item_type, error_message, source_user "
                    "LIMIT 200000"))

                # `notes` is where set_identity_status records why -- which
                # is now the enriched licence explanation rather than a raw
                # HTTP 400 (see main.explain_user_failure).
                # Every user with its state, so the report answers "which
                # mailboxes are finished" without a second page. Capped
                # because a 200-user tenant is a table, not a payload
                # problem, but a 20,000-user one would be.
                out["users"] = [
                    {"sourceUser": r["source_email"],
                     "targetUser": r["target_email"],
                     "status": r["status"] or "PENDING",
                     "services": r["services_done"] or ""}
                    for r in conn.execute(
                        "SELECT source_email, target_email, status, "
                        "services_done FROM identity_map "
                        "WHERE entity_type='user' "
                        "ORDER BY CASE status WHEN 'FAILED' THEN 0 "
                        "  WHEN 'RUNNING' THEN 1 WHEN 'PENDING' THEN 2 "
                        "  ELSE 3 END, source_email LIMIT 1000")]

                # statusAt is what lets the page say how old a failure is.
                # Without it, an error recorded 18 hours ago against target
                # accounts that have since been deleted and recreated reads
                # exactly like one from this minute -- 160 users appearing
                # broken while the run retrying them was working fine.
                # Skips, broken down by reason. Belongs on the DETAIL page
                # next to the counter that totals them -- it spent its first
                # deploy in the metrics endpoint, anchored onto a neighbour
                # that lived there, so the panel never rendered once.
                # Corpus-scoped from audit_log (not audit_counts, which has no
                # user dimension), matching itemsSkipped: excludes a previous
                # run's draft-email skips for users that no longer exist.
                out["skipped"] = [
                    {"status": r["status"], "count": r["n"]}
                    for r in conn.execute(
                        "SELECT status, COUNT(*) n FROM audit_log a "
                        "WHERE a.status LIKE 'SKIPPED%' "
                        "AND EXISTS (SELECT 1 FROM identity_map m "
                        "            WHERE m.source_email = a.source_user) "
                        "GROUP BY status ORDER BY n DESC")]
                out["uncopyableCount"], out["uncopyable"] = _uncopyable(conn)
                out["handWork"] = _hand_work(conn)
                out["relink"] = _relinks(conn)
                out["moves"] = _moves(conn)
                out["failedUsers"] = [
                    {"sourceUser": r["source_email"],
                     "targetUser": r["target_email"],
                     "status": r["status"],
                     "statusAt": r["status_at"] or "",
                     "detail": (r["notes"] or "")[:400]}
                    for r in conn.execute(
                        "SELECT source_email, target_email, notes, status, "
                        "       status_at "
                        "FROM identity_map "
                        "WHERE entity_type='user' "
                        "AND status IN ('FAILED','BLOCKED') "
                        "ORDER BY status, source_email")]
                # When did the current run start? Anything older than that
                # failed in a previous one and is queued to be retried.
                #
                # From active_jobs, which records it directly. The first
                # version inferred it as MIN(status_at) over RUNNING and
                # PENDING -- and PENDING includes users this run has not
                # touched, carrying timestamps from two days earlier, so the
                # inferred "start" landed BEFORE the failures it was meant to
                # age out and marked none of them. RUNNING alone would work
                # while a run is live and collapse the moment it finished.
                row = conn.execute(
                    "SELECT MIN(status_at) t FROM identity_map "
                    "WHERE status = 'RUNNING' AND status_at IS NOT NULL"
                ).fetchone()
                out["runStartedAt"] = _run_started_at(
                    account_id, job_admission.list_active(),
                    row["t"] if row else None)

                # What THIS run has done, separately from the cumulative
                # totals. "817,673 items migrated" is the whole ledger, and a
                # delta adding seventy items to it moves that number by a
                # rounding error -- so a run that was working looked
                # identical to one that was not.
                out["sinceRun"] = _progress_since(conn, out["runStartedAt"])
                # Who is actually working, so a run that is moving does not
                # look identical to one that has stalled.
                out["runningUsers"] = _running_users(conn)

                # AFTER runStartedAt, which it consumes. Computed before it,
                # the scope was always empty and the folder warning counted
                # every stale row in the ledger -- the exact bug this scoping
                # exists to fix.
                #
                # The survey lives in this read so the page cannot show two
                # totals that disagree: served from its own endpoint the
                # header said 382 while the panel beside it said 383, because
                # the requests landed seconds apart on a run producing
                # failures continuously.
                try:
                    dd = _ro_ledger(conn)
                    out["repair"] = _repair_payload(
                        dd, account_id, since=out.get("runStartedAt") or None)
                except Exception as exc:      # noqa: BLE001
                    out["repair"] = {"error": str(exc)[:160]}
        except Exception as exc:      # noqa: BLE001 - report, never 500
            out["error"] = f"could not read the ledger: {str(exc)[:160]}"
        return out

    # Cached and deduplicated: see _SingleFlightCache. These are the most
    # expensive reads in the API by a wide margin, and this is the only
    # endpoint anything polls on a timer.
    #
    # asOf is stamped inside the cached value, so it ages with the data
    # rather than with the request. A page polling every 5s against a 15s
    # cache otherwise shows counters that freeze and then jump, with nothing
    # on screen explaining why -- on a run moving 40 items a second that is
    # a 600-item discrepancy against the ledger and looks like a bug.
    def _timed() -> dict:
        out = _read()
        out["asOf"] = _dt.datetime.now(_dt.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        return out

    return await _off_loop(
        lambda: _DETAIL_CACHE.get(("migration_detail", account_id), _timed))


@app.get("/api/v2/nodes/join")
async def node_join_details(reveal: bool = False,
                            op: Operator = Depends(operator)):
    """What a worker node needs to reach this coordinator.

    Superadmin-only, and that is not caution for its own sake: the node
    token is currently ONE shared secret for the whole control plane, and
    the claim body carries its own accountId -- so anything holding the
    token can claim users for any account, not just the one that read it
    here. Handing it to every signed-in client would turn a per-account
    credential boundary into none at all. Making the token per-account is
    the real fix and is not done yet; until it is, this stays behind the
    role that already spans accounts.

    The token is masked unless `reveal` is asked for explicitly, so the
    common case (checking whether nodes are configured at all) does not put
    a live credential on screen or in a screenshot.
    """
    require_login(op)
    require_superadmin(op)

    def _read() -> dict:
        token = os.getenv("BITPORT_NODE_TOKEN", "").strip()
        shown = token if reveal else (
            f"{token[:4]}{'•' * 12}{token[-4:]}" if len(token) > 8 else "")
        return {
            "enabled": bool(token),
            "token": shown,
            "revealed": bool(reveal and token),
            # What a node should POST to. The public origin works today and
            # is token-authenticated; a tailnet address is tighter and is
            # what BITPORT_COORDINATOR would be set to instead.
            "coordinatorUrl": os.getenv("BITPORT_PUBLIC_ORIGIN", "").strip(),
            "leaseSeconds": user_claims_mod.LEASE_SECONDS,
        }

    return await _off_loop(_read)


class JoinCodeRequest(BaseModel):
    account_id: int | None = None


@app.post("/api/v2/nodes/join-code")
async def create_join_code(req: JoinCodeRequest, op: Operator = Depends(operator)):
    """Mint a short, single-use code for adding a machine.

    Superadmin-only, for the same reason /nodes/join is: the node token this
    eventually hands over is ONE shared secret for the whole control plane,
    and the claim body carries its own accountId -- so anything holding it
    can claim users for any account. Making the token per-account is the
    real fix and is not done yet.

    What the code changes is exposure over TIME, not who may ask. Copying
    the 43-character token onto a laptop by hand leaves it in a clipboard, a
    chat message and usually a screenshot, and it never expires. A code is
    dead in fifteen minutes and after one use.
    """
    require_login(op)
    require_superadmin(op)
    account_id = req.account_id if req.account_id is not None else op.account_id
    _require_account_access(account_id, op)
    if account_id is None:
        raise HTTPException(400, "no account to make a join code for")

    def _make() -> dict:
        code, expires_at = join_codes.create(
            account_id, created_by=str(op.name or "")[:200])
        return {"code": code, "expiresAt": expires_at,
                "lifetimeSeconds": join_codes.LIFETIME_S,
                "accountId": account_id}
    return await _off_loop(_make)


@app.get("/api/v2/j/{code}")
async def redeem_join_code(code: str, request: Request, sh: bool = False):
    """Spend a join code and return an installer that has everything in it.

    UNAUTHENTICATED, necessarily: the machine running this has no credential
    yet -- collecting one is the entire point. What stands in for auth is
    that the code is single-use, expires in fifteen minutes, is stored only
    as a hash, and is rate limited per source address.

    Served as a script rather than JSON so the whole join is one line the
    operator can read off a screen and type. The script itself is trivial --
    it sets three environment variables and pipes the real installer, which
    stays the single canonical copy on GitHub.

    The coordinator URL is taken from the request, not from configuration:
    it is by definition an address the joining machine could reach, because
    it just reached it. BITPORT_PUBLIC_ORIGIN is empty on any install
    without a public domain, which is every LAN and tailnet one.
    """
    addr = (request.client.host if request.client else "") or ""
    token = os.getenv("BITPORT_NODE_TOKEN", "").strip()
    if not token:
        raise HTTPException(503, "this control plane is not accepting nodes "
                                 "(BITPORT_NODE_TOKEN is not set)")

    def _spend() -> int:
        try:
            return join_codes.redeem(code, addr=addr)
        except join_codes.JoinCodeError as exc:
            raise HTTPException(400, str(exc)) from exc

    account_id = await _off_loop(_spend)

    # The origin the browser/CLI actually used, honouring the proxy that
    # terminated TLS -- Caddy sits in front of this on every real install.
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    origin = f"{proto}://{host}" if host else str(request.base_url).rstrip("/")
    raw = ("https://raw.githubusercontent.com/exswooning/psychic-telegram/"
           "workspace-migrator")

    if sh:
        body = (f"#!/usr/bin/env bash\n"
                f"BITPORT_COORDINATOR='{origin}' \\\n"
                f"BITPORT_NODE_TOKEN='{token}' \\\n"
                f"BITPORT_ACCOUNT='{account_id}' \\\n"
                f'  bash -c "$(curl -fsSL {raw}/install_node.sh)"\n')
    else:
        body = (f"$env:BITPORT_COORDINATOR='{origin}'\n"
                f"$env:BITPORT_NODE_TOKEN='{token}'\n"
                f"$env:BITPORT_ACCOUNT='{account_id}'\n"
                f"irm {raw}/install_node.ps1 | iex\n")
    # no-store: this body contains a live credential, and a proxy or browser
    # keeping it would outlive the single use that bounds it.
    return Response(content=body, media_type="text/plain",
                    headers={"Cache-Control": "no-store"})


@app.get("/api/v2/claims")
async def claims_list(op: Operator = Depends(operator)):
    """Who is migrating what, for this account. Operator-facing, so it goes
    through the session dependency rather than the node token."""
    require_login(op)

    def _read() -> dict:
        return {"claims": user_claims_mod.claims(op.account_id),
                "summary": user_claims_mod.summary(op.account_id)}
    return await _off_loop(_read)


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


@app.get("/api/v2/setup/tenant-inventory/scan")
async def get_tenant_inventory_scan(side: str,
                                    op: Operator = Depends(operator)):
    """The last deep scan's result, or its in-flight state."""
    if side not in ("source", "target"):
        raise HTTPException(400, "side must be source or target")
    require_login(op)

    def _read() -> dict:
        path = _inventory_scan_path(side, op.account_id)
        if not os.path.isfile(path):
            return {"running": False, "present": False}
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception as exc:      # noqa: BLE001
            return {"running": False, "present": False,
                    "error": f"could not read scan result: {str(exc)[:120]}"}

        # A scan is keyed by (account, side), not by domain, so a tenant
        # swap on this side leaves the previous tenant's walk on disk under
        # the same key. The panel adopts any scan reported present, so
        # serving a superseded one shows the old tenant as the new one.
        ok, current = _scan_domain_matches(data, side, op.account_id)
        if not ok:
            return {"running": False, "present": False,
                    "supersededDomain": data.get("domain"),
                    "currentDomain": current}

        data["present"] = True
        # How old the answer is, so the page can say so rather than
        # presenting a stale walk of the tenant as what is there now.
        finished = data.get("finishedAt")
        data["ageSeconds"] = (round(time.time() - finished, 1)
                              if finished else None)
        return _mark_stale_scan(data)

    return await _off_loop(_read)


@app.get("/api/v2/setup/scope-options")
async def get_scope_options(side: str, op: Operator = Depends(operator)):
    """What a scope chooser should offer, and which entries it may not drop.

    `required` is returned separately so the UI can render those as fixed
    rather than as unchecked boxes someone can turn off. Deselecting one
    does not produce a narrower migration -- a delegated token request fails
    WHOLE if any requested scope is ungranted, so it produces a tenant that
    cannot migrate at all. The server unions them back regardless; the UI
    showing them as locked is what stops the operator being surprised by
    that.
    """
    if side not in ("source", "target"):
        raise HTTPException(400, "side must be source or target")
    require_login(op)

    def _read() -> dict:
        import verify_scopes
        from config import Settings

        s = Settings(account_id=op.account_id)
        required = sorted(verify_scopes.required_scopes(s, side))
        everything = sorted(verify_scopes.grant_scopes(s, side))
        return {
            "side": side,
            "required": required,
            "optional": sorted(set(everything) - set(required)),
            "default": everything,
        }

    return await _off_loop(_read)


@app.get("/api/v2/setup/tenant-inventory")
async def get_tenant_inventory(side: str, limit: int = 250, deep: bool = False,
                               account_id: int | None = None,
                               op: Operator = Depends(operator)):
    """How many accounts this tenant has, and the data each one holds.

    Explicit-trigger only, never on a poll path: this makes two live Google
    calls per account, and webui_spa.py's "no live API call on a poll loop"
    rule exists for exactly this shape of endpoint. The setup panel fetches
    it once, after setup succeeds.

    `limit` bounds the per-account probing, not the account count -- the
    headcount is always the true one, and `truncated` says when the rows
    below it are a subset.

    account_id lets a superadmin read ANOTHER account's tenant -- the "all
    configured domains" list spans accounts, so opening one of those cards
    has to reach the tenant it belongs to, not the caller's. Omitted, it is
    the caller's own; given, _require_account_access refuses it unless the
    caller is that account or a superadmin, the same gate every other
    cross-account read here uses.
    """
    if side not in ("source", "target"):
        raise HTTPException(400, "side must be source or target")
    require_login(op)
    who = op.account_id if account_id is None else account_id
    if account_id is not None:
        _require_account_access(account_id, op)

    def _read() -> dict:
        import tenant_inventory
        from config import Settings

        # Settings(account_id=...), never bare: bare reads the legacy
        # env.sh tenant and would report a different customer's headcount
        # back to this caller. Enforced by tests/test_account_scoping.py.
        return tenant_inventory.snapshot(
            Settings(account_id=who), side, limit=limit, deep=deep)

    return await _off_loop(_read)


@app.get("/api/v2/setup/readiness")
async def setup_readiness(side: str, purpose: str = "migrate", account_id: int | None = None,
                          op: Operator = Depends(operator)):
    """Is this side ready for a migration or a seed -- asked of Google as that domain's own
    admin, per scope and per service (readiness.py), not inferred from setup's result."""
    if side not in ("source", "target") or purpose not in ("migrate", "seed"):
        raise HTTPException(400, "side must be source|target and purpose migrate|seed")
    require_reader(op)
    aid = account_id if account_id is not None else op.account_id
    _require_account_access(aid, op)

    def _read() -> dict:
        import readiness
        from config import Settings
        return readiness.check(Settings(account_id=aid), side, purpose)
    return await _off_loop(_read)


@app.get("/api/v2/setup/capacity")
async def setup_capacity(side: str, account_id: int | None = None, op: Operator = Depends(operator)):
    """Users and Drive storage of one side, asked of Google as its admin. A field that
    could not be read is null with the reason under `errors`."""
    if side not in ("source", "target"):
        raise HTTPException(400, "side must be source or target")
    require_reader(op)
    aid = account_id if account_id is not None else op.account_id
    _require_account_access(aid, op)

    def _read() -> dict:
        import tenant_capacity
        from config import Settings
        return tenant_capacity.read(Settings(account_id=aid), side)
    return await _off_loop(_read)


class ReuseKey(WriteAction):
    side: Literal["source", "target"]
    from_account_id: int
    account_id: int | None = None
    # Which side's key to take from the other account (default: the same side). A source
    # key can be given as a target: delegation follows the client id.
    from_side: Literal["source", "target"] | None = None


@app.post("/api/v2/setup/reuse-key")
async def reuse_key(body: ReuseKey, op: Operator = Depends(operator)):
    """Superadmin: give an account's side the key another account already holds on this
    box. Delegation follows the key's client id, so nothing needs granting again."""
    to = body.account_id if body.account_id is not None else op.account_id

    def _copy() -> tuple[bool, str]:
        fside = body.from_side or body.side
        src_cfg = accounts_auth.get_tenant_config(body.from_account_id, fside) or {}
        src = src_cfg.get("sa_key_path") or ""
        src = src if os.path.isabs(src) else os.path.join(HERE, src)
        if not src_cfg.get("domain") or not os.path.isfile(src):
            return False, f"account {body.from_account_id} has no {fside} key on this server"
        dest_dir = os.path.join(HERE, "keys", str(to))
        dest = os.path.join(dest_dir, f"{body.side}-sa.json")
        have = (accounts_auth.get_tenant_config(to, body.side) or {}).get("sa_key_path") or ""
        have = have if os.path.isabs(have) else os.path.join(HERE, have)
        held = have if have and os.path.isfile(have) else (dest if os.path.exists(dest) else "")
        if held:
            import provision_gcp
            # The SAME key already here (its domain or admin never recorded -- live, account 7's
            # source had dharan's key and no admin, so readiness said "no source domain or admin
            # set up"): complete the record. Any other key is never overwritten.
            if provision_gcp.client_id_of(held) != provision_gcp.client_id_of(src):
                return False, f"account {to} already has a different {body.side} key; it is never overwritten"
            accounts_auth.update_tenant_config(to, body.side, domain=src_cfg["domain"],
                                               admin_email=src_cfg.get("admin_email") or None)
            return True, f"{body.side} record of {src_cfg['domain']} completed from account {body.from_account_id}"
        os.makedirs(dest_dir, exist_ok=True)
        shutil.copyfile(src, dest)
        os.chmod(dest, 0o600)
        accounts_auth.update_tenant_config(to, body.side, domain=src_cfg["domain"], sa_key_path=dest,
                                           admin_email=src_cfg.get("admin_email") or None)
        return True, f"{body.side} key of {src_cfg['domain']} copied from account {body.from_account_id}"
    return await _gated(op, "setup.reuse_key", body, f"account:{to}", _copy,
                        extra_check=require_superadmin)


@app.get("/api/v2/setup/tenant-config")
async def get_tenant_config_status(side: str, account_id: int | None = None,
                                   op: Operator = Depends(operator)):
    if side not in ("source", "target"):
        raise HTTPException(400, "side must be source or target")
    require_login(op)
    aid = account_id if account_id is not None else op.account_id
    _require_account_access(aid, op)

    def _read() -> dict:
        cfg = accounts_auth.get_tenant_config(aid, side) or {}
        has_key = bool(cfg.get("sa_key_path")) and os.path.isfile(cfg["sa_key_path"])
        client_id = ""
        scopes: list[str] = []
        if has_key:
            import provision_gcp
            import verify_scopes
            from config import Settings

            client_id = provision_gcp.client_id_of(cfg["sa_key_path"])
            try:
                scopes = verify_scopes.required_scopes(
                    Settings(account_id=aid), side)
            except Exception:      # noqa: BLE001 - advisory only
                scopes = []
        return {"side": side, "domain": cfg.get("domain") or "",
                "adminEmail": cfg.get("admin_email") or "",
                "hasKey": has_key, "clientId": client_id, "scopes": scopes}
    return await _off_loop(_read)


@app.get("/api/v2/setup/verified-domains")
async def verified_domains(account_id: int | None = None,
                           op: Operator = Depends(operator)):
    """Every domain this caller has set up (source and/or target), with its
    real functional DWD status -- the same token-per-scope check dwd_status
    runs, just scoped to whoever is asking instead of always reading the
    legacy env.sh globals, and covering both sides in one call instead of
    one request per side.

    This is what answers "which domains have I actually finished setting
    up and can use" once Quick Setup has run -- reading it back needs no
    browser and no re-running any part of the wizard, since delegation
    itself was already granted; this only asks Google whether tokens for
    it are live yet.

    A side with no domain on file yet is left out of the list entirely --
    "never set up" is not the same claim as "set up but not verified",
    and showing it here as some kind of failure would be exactly that
    conflation.

    account_id names whose domains to report. Without it this always
    answered about the caller, so an operator picking a different tenant in
    the chooser got their OWN domains back and no indication of it -- the
    two things a chooser exists to distinguish, rendered identically.
    """
    require_login(op)
    account_id = account_id if account_id is not None else op.account_id
    _require_account_access(account_id, op)

    def _check_side(side: str) -> dict | None:
        import verify_scopes
        from config import Settings

        if account_id is not None:
            cfg = accounts_auth.get_tenant_config(account_id, side) or {}
            domain = cfg.get("domain") or ""
            admin_email = cfg.get("admin_email") or ""
            if not domain:
                return None
            s = Settings(account_id=account_id)
        else:
            # The legacy/tunnel caller has no tenant_configs row at all --
            # env.sh is still its real source of truth (see full_setup.py's
            # own account_id is None handling).
            s = Settings()
            domain = s.source_domain if side == "source" else s.target_domain
            admin_email = s.source_admin if side == "source" else s.target_admin
            if not domain:
                return None

        key, subject = verify_scopes._key_and_subject(s, side)
        if not os.path.isfile(key) or not subject:
            return {"side": side, "domain": domain, "adminEmail": admin_email,
                    "status": "not_set_up", "live": 0, "total": 0}
        try:
            scopes = verify_scopes.required_scopes(s, side)
            rows = verify_scopes.verify(s, side, scopes)
            missing = [r["scope"] for r in rows if not r["ok"]]
            live = len(rows) - len(missing)
            status = ("verified" if not missing
                      else "pending" if live > 0 else "not_verified")
            return {"side": side, "domain": domain, "adminEmail": admin_email,
                    "status": status, "live": live, "total": len(rows)}
        except Exception as exc:      # noqa: BLE001 - report, do not 500
            return {"side": side, "domain": domain, "adminEmail": admin_email,
                    "status": "error", "live": 0, "total": 0,
                    "error": str(exc)[:200]}

    def _read() -> dict:
        domains = [d for d in (_check_side("source"), _check_side("target"))
                  if d is not None]
        return {"domains": domains}
    return await _off_loop(_read)


@app.get("/api/v2/setup/all-domains")
async def all_configured_domains(op: Operator = Depends(operator)):
    """Every domain configured on this box, across accounts.

    verified_domains answers "the CURRENT source and target for one account",
    which is two cards. But a setup overwrites the role it targets -- set a
    new source up and the old one is gone from that view -- and a tenant can
    be configured under a different account entirely (an operator account,
    the automation account). So "which domains have I actually set up
    anywhere" had no answer on any page, and a domain that was really there
    looked missing.

    Superadmin sees every account's rows; anyone else sees only their own --
    the same account isolation every other read here enforces. No live
    Google call: this lists what is CONFIGURED (domain, admin, whether the
    key file is on disk and its client id), fast, so it can render the whole
    map at once. Live delegation status stays the per-card check the caller
    triggers by opening one.
    """
    require_login(op)
    is_super = bool(getattr(op, "is_superadmin", False))

    def _read() -> dict:
        import provision_gcp
        rows: list[dict] = []
        with cpdb.ro() as conn:
            q = ("SELECT t.account_id, t.side, t.domain, t.admin_email, "
                 "t.sa_key_path, a.email AS account_email "
                 "FROM tenant_configs t "
                 "LEFT JOIN accounts a ON a.id = t.account_id "
                 "WHERE t.domain IS NOT NULL AND t.domain != ''")
            params: tuple = ()
            if not is_super:
                q += " AND t.account_id = ?"
                params = (op.account_id,)
            q += " ORDER BY t.account_id, t.side"
            db_rows = conn.execute(q, params).fetchall()
        def _abs(k: str) -> str:
            return os.path.join(HERE, k) if k and not os.path.isabs(k) else k
        for r in db_rows:
            abspath = _abs(r["sa_key_path"] or "")
            has_key = bool(abspath) and os.path.isfile(abspath)
            client_id = provision_gcp.client_id_of(abspath) if has_key else ""
            rows.append({
                "accountId": r["account_id"],
                "accountEmail": r["account_email"] or "",
                "side": r["side"],
                "domain": r["domain"],
                "adminEmail": r["admin_email"] or "",
                "hasKey": has_key,
                "clientId": client_id,
                "superseded": False,
            })

        # Overwritten domains -- ones a setup replaced in a slot. Kept so a
        # domain a person set up never vanishes; marked so the UI can show it
        # as history rather than an active pair. Same account scoping.
        emails = {r["account_id"]: r["account_email"] for r in db_rows}
        # A domain that is back in the slot it was evicted from is not
        # history any more. Re-linking one leaves its old eviction row
        # standing, and the page then showed the SAME domain twice under one
        # account -- once live, once struck through -- which is exactly the
        # "it bumped my domain" reading the row exists to prevent. The live
        # card already represents it; the row stays in the table because the
        # eviction did happen, it just no longer holds.
        live = {(r["account_id"], r["side"], (r["domain"] or "").lower())
                for r in db_rows}
        for sup in accounts_auth.list_superseded(
                None if is_super else op.account_id):
            if (sup["account_id"], sup["side"],
                    (sup["domain"] or "").lower()) in live:
                continue
            abspath = _abs(sup.get("key_path") or "")
            has_key = bool(abspath) and os.path.isfile(abspath)
            rows.append({
                "accountId": sup["account_id"],
                "accountEmail": emails.get(sup["account_id"], ""),
                "side": sup["side"],
                "domain": sup["domain"],
                "adminEmail": sup.get("admin_email") or "",
                "hasKey": has_key,
                "clientId": (provision_gcp.client_id_of(abspath)
                             if has_key else ""),
                "superseded": True,
                # Addressable, not just displayable. (account_id, side) names
                # the LIVE occupant of a slot, so it cannot identify a row
                # this one was evicted from -- without the id, picking a
                # superseded domain would silently link whatever replaced it.
                "supersededId": sup["id"],
                "replacedBy": sup.get("replaced_by") or "",
                "supersededAt": sup.get("superseded_at") or "",
            })
        return {"domains": rows, "superadmin": is_super}
    return await _off_loop(_read)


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


@app.get("/api/v2/domain-guard/status")
async def domain_guard_status(domain: str, op: Operator = Depends(operator)):
    """Is this domain protected, and if not, who turned that off and why.

    Read-only and available to any signed-in caller (require_login, not
    require_superadmin) -- it names no secret, and the seed/reset forms
    need it to decide whether to offer "declare a sandbox" at all. Only
    the write side (revoke/restore) is superadmin-gated.
    """
    require_login(op)

    def _read() -> dict:
        import domain_guard
        d = domain.strip().lower()
        protected = domain_guard.is_protected(d)
        source_reason = domain_guard.source_refuse_reason(d)
        rec = None if source_reason else domain_guard.revocations().get(d)
        return {
            "domain": d, "protected": protected,
            # immutable: nothing can lift it -- a government domain, or PROTECTED_DOMAINS.
            # An undeclared source is refused (sourceRefused) but CAN be declared a
            # sandbox (the operator's rule, 2026-10-23); marking it immutable disabled
            # the very toggle that declares one.
            "immutable": domain_guard.is_government(d) or d in domain_guard.env_domains(),
            "sourceRefused": bool(source_reason),
            "reason": source_reason or domain_guard.refuse_reason(d),
            "revokedBy": (rec or {}).get("by"),
            "revokedReason": (rec or {}).get("reason"),
            "revokedAt": (rec or {}).get("at"),
        }
    return await _off_loop(_read)


@app.post("/api/v2/domain-guard/revoke")
async def domain_guard_revoke(body: DomainGuardRevoke,
                              op: Operator = Depends(operator)):
    """Declare a domain a sandbox: the seeder and reset/wipe tooling may
    empty or overwrite it from here on.

    This is the ONE control that turns a client tenant into something the
    seeding and reset tooling is allowed to destroy, so it gets everything
    the destructive actions it unblocks already get -- a typed-domain
    match, a required reason, and the same audit trail (_gated) -- plus
    domain_guard's own on-the-record revocation, which the startup banner
    reads back every boot so a forgotten revocation cannot stay silent.
    """
    domain = body.domain.strip().lower()
    if body.confirm_domain.strip().lower() != domain:
        raise HTTPException(
            400, f"typed {body.confirm_domain!r} does not match {domain!r}")

    def _revoke() -> tuple[bool, str]:
        import domain_guard
        try:
            rec = domain_guard.revoke(domain, op.name, body.reason)
        except (ValueError, domain_guard.DomainGuardUnavailable) as exc:
            return False, str(exc)
        return True, f"protection off since {rec['at']}"
    return await _gated(op, "domain_guard.revoke", body, domain, _revoke,
                        extra_check=require_superadmin)


@app.post("/api/v2/domain-guard/restore")
async def domain_guard_restore(body: DomainGuardRestore,
                               op: Operator = Depends(operator)):
    """Put a domain back under protection. No typed-confirm gate -- this is
    the SAFE direction, the one that stops something being destroyed rather
    than the one that allows it."""
    domain = body.domain.strip().lower()

    def _restore() -> tuple[bool, str]:
        import domain_guard
        was_off = domain_guard.restore(domain)
        return True, ("protection restored" if was_off
                      else "was already protected")
    return await _gated(op, "domain_guard.restore", body, domain, _restore,
                        extra_check=require_superadmin)


@app.post("/api/v2/setup/link-domains")
async def link_domains(body: LinkDomains, op: Operator = Depends(operator)):
    """Form a migration pair from two ALREADY-configured domains, reusing
    their existing keys -- no re-running setup.

    Delegation is granted on a tenant for a service account's CLIENT ID, not
    for whichever Bitport account happens to hold the key file. So copying an
    existing key into this account's source/target slot carries its live
    delegation with it -- which is what lets "connect two set-up domains"
    work without re-granting anything in any Admin Console.

    Superadmin to pull a key from another account (the domains are set up
    under different accounts); _require_account_access enforces it. The pair
    lands on the CALLER's account -- that is the account the migration then
    runs under -- and any key already in the caller's own slot is backed up
    first, so the link is reversible and never loses a key.
    """
    require_login(op)
    for side in (body.source_side, body.target_side):
        if side not in ("source", "target"):
            raise HTTPException(400, "side must be source or target")
    _require_account_access(body.source_account_id, op)
    _require_account_access(body.target_account_id, op)
    target = (f"{body.source_account_id}:{body.source_side} -> "
              f"{body.target_account_id}:{body.target_side}")

    def _cfg(account_id: int, side: str, sup_id: int | None) -> dict:
        """The live occupant of a slot, or the superseded row named by id.

        Normalised to get_tenant_config's shape so the copy below does not
        care which it got -- the superseded table spells the key `key_path`
        and the live one `sa_key_path`, and mixing those up would copy an
        empty path and report success.
        """
        if sup_id is None:
            return accounts_auth.get_tenant_config(account_id, side) or {}
        # Scoped to the account already checked above, so an id belonging to
        # someone else's account cannot be reached by guessing a number.
        for row in accounts_auth.list_superseded(account_id):
            if row["id"] == sup_id and row["side"] == side:
                return {"domain": row["domain"],
                        "admin_email": row.get("admin_email") or "",
                        "sa_key_path": row.get("key_path") or ""}
        return {}

    def _link() -> tuple[bool, str]:
        import shutil
        scfg = _cfg(body.source_account_id, body.source_side,
                    body.source_superseded_id)
        tcfg = _cfg(body.target_account_id, body.target_side,
                    body.target_superseded_id)
        if not scfg.get("domain"):
            return False, "the chosen source is not configured"
        if not tcfg.get("domain"):
            return False, "the chosen target is not configured"

        def _abs(k: str) -> str:
            return os.path.join(HERE, k) if k and not os.path.isabs(k) else k
        s_src = _abs(scfg.get("sa_key_path") or "")
        s_tgt = _abs(tcfg.get("sa_key_path") or "")
        if not (s_src and os.path.isfile(s_src)):
            return False, f"source {scfg['domain']} has no key on file"
        if not (s_tgt and os.path.isfile(s_tgt)):
            return False, f"target {tcfg['domain']} has no key on file"

        # Refuse a pair that would run both sides on ONE service account.
        #
        # Delegation is per client id, so a single service account CAN be
        # granted on both tenants and the pair would appear to work. What
        # it destroys is the separation the design rests on: the source
        # credential is then literally the target credential, and the
        # read-only source guarantee can never be restored, because
        # narrowing one side narrows the other.
        #
        # Confirmed live on account 68: linking a domain recorded on the
        # source side into the target slot copied source-sa.json over
        # target-sa.json, and both slots ended up on client
        # 118368418221303140838. It read as a healthy green pair, and only
        # a key-by-key comparison showed it.
        import provision_gcp
        s_cid = provision_gcp.client_id_of(s_src)
        t_cid = provision_gcp.client_id_of(s_tgt)
        if s_cid and t_cid and s_cid == t_cid:
            return False, (
                f"{scfg['domain']} and {tcfg['domain']} would both run on "
                f"service account {s_cid}, so the source credential would BE "
                "the target credential -- the source could write to the "
                "tenant it is supposed to only read. Set one of the two up "
                "in the Setup Wizard so it gets a service account of its "
                "own, then link them.")

        # Record what these slots hold NOW, while their keys are still the outgoing
        # ones. accounts_auth.update_tenant_config snapshots too, but it runs AFTER the
        # copy below, when the slot's file already holds the INCOMING key -- so the
        # "backup" of the evicted domain was a copy of the domain that replaced it,
        # and re-linking the evicted domain later wired it to the wrong tenant's key
        # (delegation 0/11, reported as a healthy link). snapshot_superseded is
        # idempotent, so the later call becomes a no-op.
        for slot, cfg in (("source", scfg), ("target", tcfg)):
            accounts_auth.snapshot_superseded(op.account_id, slot, cfg["domain"])

        dest_dir = os.path.join(HERE, "keys", str(op.account_id))
        os.makedirs(dest_dir, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        for role, src_file in (("source", s_src), ("target", s_tgt)):
            dest = os.path.join(dest_dir, f"{role}-sa.json")
            # Linking a domain that ALREADY occupies this slot on this
            # account points the copy at its own destination, and
            # shutil.copy2 raises SameFileError -- which failed the whole
            # link, so a pair could be set once and never re-confirmed or
            # half-changed afterwards. Confirmed live: re-running the same
            # pick returned "'keys/68/target-sa.json' and
            # 'keys/68/target-sa.json' are the same file". Nothing to copy
            # and nothing to back up; the slot is already what was asked
            # for.
            if os.path.isfile(dest) and os.path.samefile(src_file, dest):
                continue
            # Back up anything already in this slot -- never lose a key the
            # caller's account already had, so the link is reversible.
            if os.path.isfile(dest):
                shutil.copy2(dest, f"{dest}.bak-{stamp}")
            shutil.copy2(src_file, dest)
        accounts_auth.update_tenant_config(
            op.account_id, "source", domain=scfg["domain"],
            admin_email=scfg.get("admin_email") or "",
            sa_key_path=f"keys/{op.account_id}/source-sa.json")
        accounts_auth.update_tenant_config(
            op.account_id, "target", domain=tcfg["domain"],
            admin_email=tcfg.get("admin_email") or "",
            sa_key_path=f"keys/{op.account_id}/target-sa.json")
        detail = f"{scfg['domain']} -> {tcfg['domain']}"
        d_ok, d_detail = _start_discovery(op.account_id, scfg["domain"], tcfg["domain"])
        detail += f"; discovery {'started' if d_ok else 'not started'}: {d_detail}"
        return True, detail + _license_headroom_warning(op.account_id)

    return await _gated(op, "setup.link_domains", body, target, _link)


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
    import shutil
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


@app.post("/api/v2/nodes/connect")
async def connect_to_coordinator(req: ConnectRequest,
                                 op: Operator = Depends(operator)):
    """Join THIS machine to another Bitport as a worker node.

    The other half of the join code. The code already turns joining into one
    line, but that line still needs a terminal -- and a machine running this
    UI does not need one: it can redeem the code itself and write its own
    node.env.

    Runs on the machine being joined, by its own admin, against a
    coordinator they hold a code for. It is an outbound call, the same one
    the installer makes; nothing here lets a coordinator reach in.
    """
    require_login(op)
    require_superadmin(op)

    coordinator, code = req.coordinator.strip(), req.code.strip()
    if req.command and not (coordinator and code):
        # Paste the whole line rather than picking it apart by hand -- it is
        # on the clipboard already, and splitting a URL correctly is exactly
        # the sort of step that gets done wrong once and blamed on the tool.
        m = re.search(r"(https?://[^\s'\"]+)/api/v2/j/([A-Za-z0-9-]+)",
                      req.command)
        if m:
            coordinator, code = m.group(1), m.group(2)
    if not coordinator or not code:
        raise HTTPException(400, "need a coordinator address and a join code "
                                 "-- or paste the whole command line")
    if not coordinator.startswith(("http://", "https://")):
        coordinator = "https://" + coordinator

    def _join() -> dict:
        import urllib.request
        url = f"{coordinator.rstrip('/')}/api/v2/j/{code}?sh=true"
        try:
            with urllib.request.urlopen(url, timeout=30) as resp:
                body = resp.read().decode()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode()[:200]
            raise HTTPException(400, f"the coordinator refused that code: "
                                     f"{detail}") from exc
        except Exception as exc:      # noqa: BLE001
            raise HTTPException(400, f"cannot reach {coordinator}: "
                                     f"{str(exc)[:160]}") from exc

        # The redeem route serves a shell script that sets exactly these.
        got = dict(re.findall(r"(BITPORT_[A-Z_]+)='([^']*)'", body))
        token = got.get("BITPORT_NODE_TOKEN", "")
        account = got.get("BITPORT_ACCOUNT", "")
        if not token:
            raise HTTPException(502, "the coordinator's reply carried no node "
                                     "token -- is it running a current Bitport?")

        # Written where node_agent.py and both installers look for it, mode
        # 600: a token in a world-readable file is a token every process on
        # this machine has.
        path = os.path.join(HERE, "node.env")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"BITPORT_COORDINATOR={got.get('BITPORT_COORDINATOR', coordinator)}\n")
            fh.write(f"BITPORT_NODE_TOKEN={token}\n")
            fh.write(f"BITPORT_NODE_ID={socket.gethostname()}\n")
            fh.write(f"BITPORT_ACCOUNT={account}\n")
        # Start it now, rather than printing a command for someone to run.
        #
        # A node that has joined but has no agent running is invisible and
        # inert: it shows offline on the coordinator's Machines list, and
        # pressing Start does nothing to it, with nothing anywhere saying
        # why. Observed exactly once, which was enough -- a laptop sat
        # "offline, 7h ago" because joining and running were two steps and
        # only the first had happened.
        agent = _start_node_agent()
        return {"ok": True, "coordinator": got.get("BITPORT_COORDINATOR", coordinator),
                "accountId": int(account) if account.isdigit() else None,
                "nodeId": socket.gethostname(), "envPath": path,
                "agentStarted": agent["started"], "agentDetail": agent["detail"]}
    return await _off_loop(_join)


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


@app.get("/api/v2/nodes/join-code/status")
async def join_code_status(code: str, op: Operator = Depends(operator)):
    """Has a machine redeemed this code yet?

    The page that minted it polls this, because until now the operator ran a
    command on another computer and came back to a page still saying zero
    nodes, with nothing to say whether it had worked.

    Superadmin-gated even though the caller must already know the code:
    otherwise this answers "does this code exist" for anyone who asks, which
    is a probe oracle against the one thing standing in for authentication
    on the redeem route.
    """
    require_login(op)
    require_superadmin(op)

    def _read() -> dict:
        return join_codes.status(code)
    return await _off_loop(_read)


@app.get("/api/v2/nodes/directive")
async def get_node_directive(account_id: int, node_id: str = "",
                             _: None = Depends(node_auth)):
    """What a node should be doing. Polled BY the node, never pushed to it.

    node_auth, not a session: the caller is a machine holding the node
    token. It is deliberately the only thing the coordinator tells a node,
    and it tells it only when asked -- nothing here opens a connection to a
    node, which is the property that keeps a compromised dashboard from
    becoming a way onto every machine holding service-account keys.
    """
    def _read() -> dict:
        # Both reads inside the one connection: the second used to sit after
        # the `with` had closed it, which every caller saw as a 500.
        with cpdb.ro() as conn:
            row = conn.execute(
                "SELECT run, services, kind, seed_body, updated_at "
                "FROM node_directives WHERE account_id=?",
                (account_id,)).fetchone()
            # AND the tenant's directive with this machine's own switch, so
            # a laptop can be excluded from a run without stopping the run.
            # An unknown node_id is treated as allowed: a node that has not
            # heartbeated yet must not be silently idle on its first poll,
            # which would look exactly like a broken install.
            takes = True
            if node_id:
                n = conn.execute("SELECT takes_work FROM fleet_nodes "
                                 "WHERE node_id=?", (node_id,)).fetchone()
                takes = bool(n["takes_work"]) if n else True
        run = bool(row["run"]) if row else False
        seed_body = None
        if row and row["seed_body"]:
            try:
                seed_body = json.loads(row["seed_body"])
            except (TypeError, ValueError):
                # A row a future column shape cannot parse must not take the
                # whole poll down -- the node just sees no seed body and
                # logs a refusal, the same as any other bad request.
                seed_body = None
        return {"accountId": account_id,
                "run": run and takes,
                "tenantRun": run,
                "takesWork": takes,
                "kind": (row["kind"] if row else "migrate") or "migrate",
                "seed": seed_body,
                "services": (row["services"] if row else "") or "",
                "updatedAt": row["updated_at"] if row else ""}
    return await _off_loop(_read)


@app.post("/api/v2/nodes/directive")
async def set_node_directive(req: DirectiveRequest,
                             op: Operator = Depends(operator)):
    """Turn a tenant's node work on or off.

    Writes an intention; it does not reach out to anything. A node applies
    it the next time it asks, which is within its poll interval.
    """
    require_login(op)
    require_superadmin(op)
    account_id = req.account_id if req.account_id is not None else op.account_id
    _require_account_access(account_id, op)
    if account_id is None:
        raise HTTPException(400, "no account to set a directive for")
    kind = (req.kind or "migrate").strip().lower()
    if kind not in ("migrate", "seed"):
        raise HTTPException(400, f"kind must be 'migrate' or 'seed', got {kind!r}")
    seed_body_json = ""
    if kind == "seed" and req.run:
        # Validated with the SAME function a local seed uses -- domain_guard,
        # the typed-domain confirmation, scale, users, the worker ceiling --
        # before a single byte is written. A directive that fails this can
        # never reach a node to fail there instead, silently, in a log an
        # operator has no route to.
        import webui
        argv, _env, err = webui.seed_argv(req.seed or {}, account_id)
        if err:
            raise HTTPException(400, err)
        seed_body_json = json.dumps(req.seed or {})

    def _write() -> dict:
        # Audited: this starts writes against a live tenant from a machine
        # that is not this one, and "who turned this on" is the first
        # question after a surprise.
        action = cpdb.begin_action(
            actor=str(op.name or "") or "operator", actor_role="superadmin",
            action=f"start node {kind}" if req.run else "stop node work",
            reason=(f"services={req.services or 'all'}" if kind == "migrate"
                    else f"seed domain={(req.seed or {}).get('confirm_domain', '')}"),
            target=f"account {account_id}", params={"run": req.run, "kind": kind},
            account_id=account_id)
        with cpdb.rw() as conn:
            conn.execute(
                "INSERT INTO node_directives (account_id, run, services, "
                "kind, seed_body, updated_at, updated_by) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(account_id) DO UPDATE SET run=excluded.run, "
                "services=excluded.services, kind=excluded.kind, "
                "seed_body=excluded.seed_body, updated_at=excluded.updated_at, "
                "updated_by=excluded.updated_by",
                (account_id, 1 if req.run else 0, req.services[:200], kind,
                 seed_body_json,
                 time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                 str(op.name or "")[:200]))
        cpdb.finish_action(action, "ok", "")
        return {"accountId": account_id, "run": req.run, "kind": kind,
                "services": req.services}
    return await _off_loop(_write)


class NodeWorkFlag(BaseModel):
    node_id: str
    takes_work: bool


@app.post("/api/v2/nodes/takes-work")
async def set_node_takes_work(req: NodeWorkFlag,
                              op: Operator = Depends(operator)):
    """Include or exclude one machine from the work.

    Still nothing pushed: this sets a flag the node reads on its next poll,
    the same way the tenant-level directive works. Excluding a machine
    therefore takes effect within a poll, and a node already migrating a
    user finishes that user first -- stopping mid-user strands a mailbox.
    """
    require_login(op)
    require_superadmin(op)

    def _write() -> dict:
        with cpdb.rw() as conn:
            cur = conn.execute(
                "UPDATE fleet_nodes SET takes_work=? WHERE node_id=?",
                (1 if req.takes_work else 0, req.node_id))
            if cur.rowcount == 0:
                raise HTTPException(404, f"no machine called {req.node_id!r} "
                                         "has checked in")
        return {"nodeId": req.node_id, "takesWork": req.takes_work}
    return await _off_loop(_write)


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


@app.get("/api/v2/deadman/status")
async def deadman_status(op: Operator = Depends(operator)):
    """The countdown, and every signal feeding it.

    Superadmin-only: it lists the paths that would be destroyed and how long
    is left, which is a map of where the credentials are and when nobody is
    watching them.
    """
    require_login(op)
    require_superadmin(op)

    def _read() -> dict:
        import deadman
        cfg = deadman.load()
        sig = deadman.signals()
        seen, why = deadman.last_seen(cfg)
        ok, state = deadman.armed()
        days = float(cfg.get("days") or 0)
        age = (time.time() - seen) if seen else None
        return {
            "armed": ok, "state": state, "days": days,
            "signals": {k: (None if not v else round(time.time() - v))
                        for k, v in sig.items()},
            "newestSignal": why if seen else "",
            "secondsSinceSeen": None if age is None else round(age),
            "secondsRemaining": (None if (age is None or not days)
                                 else round(days * 86400 - age)),
            "targets": deadman.targets(cfg),
            "requireCheckin": bool(cfg.get("require_checkin")),
            "emailConfigured": bool(
                deadman._email_config().get("DEADMAN_EMAIL_TO")),
            # Whether an authenticator has been admitted. A boolean, never
            # the seed -- this is the one read on the page that loads
            # automatically, and the seed must not ride along with it.
            "enrolled": _checkin_enrolled(),
        }
    return await _off_loop(_read)


class TotpSecret(BaseModel):
    email: str
    secret: str


@app.get("/api/v2/mfa/code")
async def mfa_code(email: str = "", op: Operator = Depends(operator)):
    """The current authenticator code for an account we hold a seed for.

    Superadmin-only. This is the second factor for an account that can
    administer a Google tenant -- handing it to any signed-in caller would
    make the session cookie sufficient for both factors.

    Returns the seconds remaining as well as the code, because a code with
    two seconds left will be rejected by the time it is typed, and a UI that
    cannot say so invites exactly that.
    """
    require_login(op)
    require_superadmin(op)

    def _read() -> dict:
        import totp
        known = sorted(totp.load_secrets())
        who = (email or "").strip().lower()
        if not who:
            return {"accounts": known, "code": "", "secondsRemaining": 0,
                    "email": ""}
        got = totp.code_for(who)
        if not got:
            return {"accounts": known, "code": "", "secondsRemaining": 0,
                    "email": who, "error": f"no authenticator seed stored for {who}"}
        code, left = got
        return {"accounts": known, "email": who, "code": code,
                "secondsRemaining": left, "period": totp.PERIOD}
    return await _off_loop(_read)


@app.get("/api/v2/mfa/qr")
async def mfa_qr(email: str = "", op: Operator = Depends(operator)):
    """The QR and setup key to sync a phone with an EXISTING seed.

    Superadmin-only, like the code itself: the otpauth URI carries the
    secret, so this is the second factor in scannable form.

    Never creates a seed. A QR request is a read; minting a second factor as
    a side effect of someone clicking "show QR" -- one they would then
    assume had existed all along -- is the kind of surprise that has no place
    anywhere near the account that arms the wipe switch.
    """
    require_login(op)
    require_superadmin(op)
    # Reading the QR is how a SECOND phone gets the seed, so for the
    # check-in account it is an admission like any other.
    _refuse_new_authenticator(email)

    def _read() -> dict:
        import totp
        got = totp.qr_for((email or "").strip().lower())
        if not got:
            return {"error": f"no authenticator seed stored for {email}"}
        return got
    return await _off_loop(_read)


@app.post("/api/v2/mfa/secret")
async def mfa_store_secret(req: TotpSecret, op: Operator = Depends(operator)):
    """Store an account's authenticator seed.

    Audited without the secret in it: the point of the record is that
    somebody added a second factor to the machine, not what it was.
    """
    require_login(op)
    require_superadmin(op)
    # Writing over the check-in seed retires the phone that holds the
    # current one -- the machine would then wipe itself on schedule because
    # the codes stopped matching.
    _refuse_new_authenticator(req.email)

    def _write() -> dict:
        import totp
        try:
            totp.save_secret(req.email, req.secret)
        except Exception as exc:      # noqa: BLE001
            raise HTTPException(400, f"that does not look like a valid "
                                     f"authenticator secret: {str(exc)[:120]}") from exc
        action = cpdb.begin_action(
            actor=str(op.name or "") or "operator", actor_role="superadmin",
            action="store an authenticator seed",
            reason="enables unattended sign-in for this account",
            target=req.email, params={}, account_id=None)
        cpdb.finish_action(action, "ok", "")
        code, left = totp.code_for(req.email)
        return {"ok": True, "email": req.email, "code": code,
                "secondsRemaining": left}
    return await _off_loop(_write)


@app.post("/api/v2/deadman/touch")
async def deadman_touch(op: Operator = Depends(operator)):
    """I am here. Reset the countdown.

    Needed because the web-UI signal reads the newest SESSION, and a session
    is created at sign-in, not on every request. Someone already signed in
    could therefore watch the countdown page tick to zero and be destroyed
    by the automation while looking straight at it -- which is the single
    worst failure this feature could have.

    A deliberate act rather than a side effect of loading the page: a
    forgotten open tab should not keep a dead man switch alive forever,
    which is exactly what "any page view resets it" would mean.
    """
    require_login(op)
    require_superadmin(op)

    def _touch() -> dict:
        import deadman
        deadman.main(["--touch"])
        seen, why = deadman.last_seen(deadman.load())
        return {"ok": True, "newestSignal": why,
                "secondsSinceSeen": round(time.time() - seen) if seen else None}
    return await _off_loop(_touch)


@app.get("/api/v2/deadman/enrol")
async def deadman_enrol(op: Operator = Depends(operator)):
    """The QR and setup key for the check-in account.

    Superadmin-only, and not fetched unless asked for: this returns the
    SEED, and a page that renders it on every load leaves the second factor
    for the wipe switch sitting on any screen left open.

    Re-enrolling returns the existing seed rather than a new one. Rotating
    it silently would leave the phone holding the old one, and the machine
    would then wipe itself on schedule because the codes stopped matching --
    which is the worst possible way for an enrolment bug to show up.
    """
    require_login(op)
    require_superadmin(op)
    _refuse_new_authenticator()

    def _read() -> dict:
        import totp
        return totp.enrol(CHECKIN_ACCOUNT)
    return await _off_loop(_read)


class CheckinRequest(BaseModel):
    code: str
    email: str = ""


@app.post("/api/v2/deadman/checkin")
async def deadman_checkin(req: CheckinRequest, op: Operator = Depends(operator)):
    """Prove you are alive by typing a current 2-Step code.

    The difference between this and /touch is the whole reason a 12-hour
    deadline is defensible. /touch is a button: anything holding a
    superadmin session can press it, including automation that outlives its
    owner. This needs the second factor, so it is evidence about a PERSON,
    not about the machine still being in use.

    The code is not logged anywhere -- not in the audit trail, not in the
    switch's own log, which records only which account matched.
    """
    require_login(op)
    require_superadmin(op)

    def _checkin() -> dict:
        import deadman
        ok, who = deadman.record_checkin(req.code, req.email)
        if not ok:
            # 200 with ok=false, deliberately: a 401 here would be
            # indistinguishable from the session having expired, and the one
            # thing this form must never do is tell somebody their check-in
            # failed for a reason they cannot act on.
            return {"ok": False, "error": who}
        seen, why = deadman.last_seen(deadman.load())
        return {"ok": True, "account": who, "newestSignal": why,
                "secondsSinceSeen": round(time.time() - seen) if seen else 0}
    return await _off_loop(_checkin)


@app.post("/api/v2/deadman/wipe")
async def deadman_wipe_now(req: WipeNowRequest,
                           op: Operator = Depends(operator)):
    """Destroy the credentials and tenant data NOW.

    The reason this button exists: the automatic timer is for when nobody
    CAN press it. If the owner is present and wants the material gone -- a
    stolen laptop, a co-administrator who should no longer have root -- then
    waiting out a deadline is the wrong behaviour, and so is making them
    find an SSH client.

    Gated on typing the word, not on a checkbox. This is irreversible, it
    takes out live tenants' credentials, and the audit row is written BEFORE
    the deletion so the record survives the thing it records.
    """
    require_login(op)
    require_superadmin(op)
    if req.confirm != "WIPE":
        raise HTTPException(400, "type WIPE to confirm -- this is permanent")

    def _fire() -> dict:
        import deadman
        action = cpdb.begin_action(
            actor=str(op.name or "") or "operator", actor_role="superadmin",
            action="dead man switch: wipe now",
            reason=req.reason[:300] or "no reason given",
            target="credentials and tenant data", params={}, account_id=None)
        cfg = deadman.load()
        deadman.notify("[Bitport] wiped on request",
                       f"{op.name or 'an operator'} triggered an immediate "
                       f"wipe. Reason: {req.reason or 'none given'}")
        removed = deadman.wipe(cfg, dry=False)
        try:
            cpdb.finish_action(action, "ok", "; ".join(removed)[:500])
        except Exception:      # noqa: BLE001 - the ledger may be gone now
            logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return {"ok": True, "removed": removed}
    return await _off_loop(_fire)


@app.post("/api/v2/fleet/heartbeat")
async def heartbeat(hb: Heartbeat, _: None = Depends(node_auth)):
    await _off_loop(cpdb.upsert_node, hb.node_id,
                    **hb.model_dump(exclude={"node_id"}))
    await HUB.broadcast(_envelope("NODE_HEARTBEAT", hb.model_dump()))
    return {"ok": True}


import error_resolution_api
error_resolution_api.register(app, sys.modules[__name__])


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
