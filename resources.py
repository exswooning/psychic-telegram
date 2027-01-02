"""
resources.py
============
Size the worker pools to the machine actually running the job.

Why this is not just `cpu_count()`
----------------------------------
Migrating and seeding are I/O-bound, so on paper you can run far more workers
than cores. What actually bites is **memory**: every worker buffers file
content in flight, and once the machine starts swapping, a worker stalls on
disk long enough for the *socket* to time out. The failure then arrives as
`The read operation timed out` — indistinguishable from a network fault, and
it sends you debugging the wrong system entirely.

That is not hypothetical. An 8 GB M1 Air with 5.3 GB of its 6 GB swap already
in use ran five seeding workers at `medium` scale and produced exactly that:
five identical timeouts, thirty minutes, zero users seeded. The same code with
two workers at a smaller scale worked on the first try.

So "use all available resources" is implemented as "measure what is available
and fit inside it". On a large host that means scaling up; on a constrained
one it means refusing to make things worse.

    python3 resources.py            # report and recommend
"""

from __future__ import annotations

import logging

import os
import subprocess
import sys
import time
from dataclasses import dataclass, field

# Fixed per-worker overhead in MB: the discovery documents, the two API
# client objects and the TLS session each thread holds. Measured, not
# guessed -- see mb_per_worker().
WORKER_BASE_MB = 40

# How many chunk-sized buffers a worker can hold at once. A download drains
# into one while an upload streams from another, so two, with the third as
# headroom for the copy that overlaps them.
CHUNK_BUFFERS_PER_WORKER = 3


def mb_per_worker(chunk_bytes: int | None = None, transfer_mode: str | None = None) -> int:
    """Peak resident memory one worker needs, in MB.

    This was the constant 320, derived when a download drained through the
    google-api-client default chunk size of 100 MB. drive_engine._download_via
    has since pinned the chunk explicitly, and said in its own comment that
    doing so "makes per-worker peak memory a known quantity, which is what
    lets resources.py derive a worker count instead of guessing one" -- but
    the guess stayed here anyway, so the whole benefit went unclaimed.

    Live check on a 9-worker run: 453 MB peak for the entire process, about
    50 MB a worker against a 320 MB budget. Sized for a buffer six times
    larger than any worker can now allocate, the box ran at a fifth of the
    concurrency its RAM supported -- while CPU sat 82% idle.

    Still deliberately generous. Under-estimating this is the swap stall the
    module exists to prevent, and that failure (30 minutes of socket
    timeouts) is far worse than running a few workers short.

    CHUNK_BUFFERS_PER_WORKER only ever modelled download_upload's own chunk
    buffering (drive_engine._download_via draining a chunk while another
    uploads) -- server_side's _sync_server_side never streams a file's bytes
    through this process at all, files.copy() is a small JSON request/response,
    so charging it the same buffer budget as a real byte-mover was sizing every
    server_side worker for memory it never touches. It still gets the fixed
    per-thread overhead (WORKER_BASE_MB: the discovery documents, the two API
    client objects, the TLS session), just none of the chunk-buffer inflation.
    """
    if transfer_mode is None:
        # Same reasoning as chunk_bytes below: read the environment directly,
        # not via Settings(), to avoid re-entering this module before
        # recommend() exists.
        transfer_mode = os.getenv("TRANSFER_MODE", "download_upload")
    if transfer_mode in ("server_side", "move"):     # no bytes through this host
        return WORKER_BASE_MB
    if chunk_bytes is None:
        # Read from the environment, NOT via Settings().
        #
        # This runs at module level (MB_PER_WORKER below), and Settings()
        # calls config._auto(), which imports this module -- so constructing
        # Settings here re-enters `resources` before recommend() is defined
        # and raises AttributeError: partially initialized module. config
        # then swallows that and hands out fallback sizing. The same circular
        # shape this codebase has already been bitten by twice.
        #
        # The env var is the same input Settings reads for this field, so
        # nothing is lost by reading it directly, and the dependency
        # disappears entirely.
        chunk_bytes = int(os.getenv("DOWNLOAD_CHUNK_BYTES", 0) or
                          8 * 1024 * 1024)
    chunk_mb = max(1, int(chunk_bytes) // (1024 * 1024))
    return max(64, WORKER_BASE_MB + CHUNK_BUFFERS_PER_WORKER * chunk_mb)


# Kept as a module-level name because callers and tests import it directly.
MB_PER_WORKER = mb_per_worker()

# The seeder's own figure, and deliberately not MB_PER_WORKER.
#
# That constant is derived from the MIGRATOR streaming a real file through
# memory (see its comment above). The seeder does no such thing: it
# generates small synthetic files, and its workers are threads sharing one
# interpreter rather than separate processes. Measured on the live VPS
# mid-run -- one seed process, 10 threads, 157 MB RSS total -- that is
# ~17 MB per worker, so charging each one 320 MB under-sized the pool by
# roughly 19x and left the run memory-bound at 9 workers on a box with
# 2.9 GB free. 64 MB keeps a ~3.7x margin over what was actually observed.
# Raised from 64 once the seeder went concurrent *within* a user. A user
# is no longer one thread with one client: it runs 4 leaf + 4 mail workers
# (SEED_LEAF_WORKERS / SEED_MAIL_WORKERS), and each resolves its own API
# client because httplib2.Http is not thread-safe. Measured on the VPS: a
# full drive+gmail+calendar client set is 22 MB, so a user costs roughly
# 22 + 7*(4+4) = 78 MB. 128 keeps a real margin over that while still
# leaving room for ~23 concurrent users on a 3 GB box.
SEED_CLIENT_SET_MB = 22     # one drive+gmail+calendar client set, measured
SEED_THREAD_CLIENT_MB = 7   # each extra worker resolves its own, measured


def seed_payload_mb() -> int:
    """The largest single upload buffer one concurrent user can hold, in MB.

    The constants above model API CLIENTS. They do not model what is being
    uploaded, and for an ordinary corpus that is right -- its files average
    tens of KB. Two opt-in features break that assumption badly:

        --big-file-mb N        one N MB binary per user (the >25 MB Gmail
                               attachment case), default off
        --target-gb-per-user   50 MB filler chunks until quota is reached

    Both are careful to generate their blob ONCE and cache it. That does
    not help: seed_sandbox._media() wraps every upload in io.BytesIO(data),
    and BytesIO COPIES its buffer -- so the payload is resident once per
    user in flight, not once per run. At 18 concurrent users a 50 MB filler
    chunk is 900 MB nobody budgeted for, against a per-user charge of 127.

    This is the same failure the docstring below describes for
    SEED_MAIL_WORKERS: an input that silently invalidates the budget it
    feeds. Read from the environment for the same reason those are -- the
    seeder sets both before it sizes its pool.
    """
    def _mb(name: str) -> int:
        try:
            return max(0, int(os.getenv(name, "0") or 0))
        except ValueError:
            return 0
    # max, not sum: a user is doing one upload at a time per thread, and the
    # top-up pass and the corpus pass do not overlap.
    return max(_mb("SEED_BIG_FILE_MB"), _mb("SEED_FILLER_MB"))



def mb_per_seed_worker(mail_workers: int | None = None,
                       leaf_workers: int | None = None) -> int:
    """Peak resident memory one seeded USER needs, in MB.

    The comment above states the arithmetic -- 22 + 7*(4+4) = 78 -- and then
    the constant beside it was typed as 128 and frozen. So SEED_MAIL_WORKERS
    is an environment variable that silently invalidates the budget it is an
    input to: setting it to 8 doubles the per-user thread count while the
    sizing keeps charging for 4, and the box quietly over-commits. That is
    the same failure MB_PER_WORKER had, in a smaller form.

    The two pools are counted SEPARATELY now. They were both charged off
    SEED_MAIL_WORKERS -- "both pools are sized by this one knob, hence 2x"
    -- which was true only while the leaf pool had no knob of its own. It
    has one (SEED_LEAF_WORKERS), so raising it bought threads the budget
    never charged for: exactly the over-commit this function exists to
    prevent, reintroduced through the other pool. On a box with no swap
    that is an OOM kill, not a stall.

    The 1.3 margin is the headroom the frozen 128 carried over its own 78
    and is kept deliberately.
    """
    if mail_workers is None:
        mail_workers = max(1, int(os.getenv("SEED_MAIL_WORKERS", "4")))
    if leaf_workers is None:
        # The SATURATING count, not the budget-aware one. This runs at module
        # level (MB_PER_SEED_WORKER below) and seed_shape() probes the
        # machine -- which would re-enter this module before cached_probe
        # exists and hand out fallback sizing, the circular shape this file
        # already documents twice. Callers that want the real per-user cost
        # of a chosen shape pass leaf_workers in; best_shape always does.
        leaf_workers = max(1, int(os.getenv("SEED_LEAF_WORKERS", "0"))
                           or saturating_leaf_workers())
    per_user = (SEED_CLIENT_SET_MB
                + SEED_THREAD_CLIENT_MB * (mail_workers + leaf_workers)
                + seed_payload_mb())
    return max(64, int(per_user * 1.3))


# Drive's sustained per-account write ceiling. Not ours to raise; the only
# question is how much of it we use.
#
# Was 3.0, an assumed figure never actually measured against a live
# account. Corrected against a real, isolated, single-user `huge` Drive
# pass (source.sarafgloabalexim.com, seeduser200, --only drive, 22-23
# threads, nothing else running): the observed rate climbed to 2.2/sec by
# minute 13, then the very fact that real 429s started arriving there and
# the AdaptiveRateLimiter backed off is the measurement -- it settled at
# 0.9/sec and held for the rest of an hour-plus run once it found the
# real floor. 3.0 was never reachable; every run that auto-sized enough
# threads to aim for it was paying for an overshoot-then-backoff cycle
# that finished SLOWER than the 11-thread runs that stayed under it by
# accident.
DRIVE_WRITES_PER_SEC = 0.9

# Migration's own ceiling, kept SEPARATE from the seeding one above.
#
# They are not the same workload and must not share a number. Seeding
# CREATES each file from nothing -- an upload per leaf, which is what the
# 0.9 above was measured against. Migration COPIES, server-side, where the
# bytes never touch this host; drive_engine's own note puts that at ~5.7
# API calls per file against a per-account ceiling of 3.
#
# They were briefly the same constant, and it did real damage: correcting
# the seed ceiling 3.0 -> 0.9 silently cut migration's per-user file pool
# from 4 to 1, so a live run copied files one at a time. It surfaced as a
# long tail crawling at 115 rows/min with 24 large users in flight -- and
# nothing in the run pointed at the cause, because the number that moved
# was measured on a different service entirely.
#
# Still a stand-in, not a measurement: 3.0 is what migration ran at before
# the collision. What this run DOES establish is that it is nowhere near
# the ceiling -- 34 rate-limit errors in 680,000 ledger rows (0.005%), and
# the project limiter climbed to 1,200/s without Google pushing back. It
# gets the same treatment the seed constant got once a migration is
# profiled on purpose rather than in passing.
MIGRATE_WRITES_PER_SEC = float(os.getenv("MIGRATE_WRITES_PER_SEC", "3.0"))

# How long one leaf file actually takes, end to end.
#
# The leaf pool was frozen at 4 threads, derived in corpus.py from a round
# trip "measured ~1.18s" -- 4 x 1/1.18 = 3.4/sec, which fed the ceiling
# exactly. Measured again on a live `huge` seed: 5.4s, because most leaves
# are Docs and Sheets created from uploaded text, and Drive CONVERTS those.
# At 5.4s the same 4 threads deliver 0.74 writes/sec -- a quarter of the
# ceiling the number was chosen to saturate.
#
# Measured a third time against a real 299-user `huge` seed (the manifest's
# own per-user elapsed_sec, not a stopwatch): mean 3734s/user at the 11
# threads that run actually used, against SEED_FIXED_SECONDS + 2273 items
# implying 15.0s -- not 5.4s. Backing out the number the same way each
# time is the point: 5.4 was itself a correction, not a ceiling on how
# wrong this can be.
#
# Overridable because it is also a property of the MACHINE, which this
# round surfaced for the first time: a helper node seeding the same tenant
# over a home connection through Tailscale, rather than from the
# coordinator's own datacenter link, measured 4272s/user on the identical
# corpus -- slower despite more threads. That is a different network path
# to Google, not evidence this constant is wrong for the box it was
# measured on. A node with materially different reach to Google should set
# its own SEED_LEAF_SECONDS rather than share this one.
SEED_LEAF_SECONDS = float(os.getenv("SEED_LEAF_SECONDS", "15.0"))

# The same question on the migration side, and it has now been measured once.
#
# 1.33 was never a measurement -- it was "~3 target-account writes per file
# against 3/sec needs about that many in flight" backed out algebraically
# from the OLD frozen drive_file_workers=4, the same shape SEED_LEAF_SECONDS
# was in before it got measured (and corrected twice more after that).
#
# Measured against a live server_side run (~4,200s, 97,340 files copied,
# metrics snapshotted via db.latest_metrics -- see CLAUDE.md): p50 latency
# per labelled call, weighted by how often that call actually happens per
# file copied (calls / files.copy count, since files.copy is exactly 1:1) --
#
#   drive.files.copy            1.000 x 1.483s = 1.483s
#   drive.files.move  (staging) 1.000 x 0.687s = 0.687s  (proxied: this
#     label did not exist yet in the run measured -- see drive_engine.py's
#     files().update(...removeParents=self._staging_drive_id...) -- so its
#     cost is stood in by drive.files.update.mtime's p50, the closest
#     same-shape call (a parents-only files.update, no payload). Re-measure
#     once a run has accumulated real drive.files.move samples.
#   drive.permissions.list      0.649 x 0.263s = 0.171s
#   drive.permissions.create    0.048 x 0.821s = 0.040s
#   drive.permissions.create.batch 0.008 x 1.568s = 0.012s
#   drive.files.update.mtime    0.104 x 0.687s = 0.072s
#   drive.files.get.mtime       0.014 x 0.265s = 0.004s
#                                              ------
#                                                2.47s
#
# Deliberately excludes the generic "drive" catch-all label (4.1 calls/file
# in that same run): it mixes once-per-USER setup (staging drive create/
# list/grant/delete) and once-per-FOLDER traversal calls with whatever
# per-file cost it also carries, and there is no way to separate them
# without labelling every call individually -- which is what this change
# does for the one per-file call that was missing a label. Folding it in
# anyway would have produced a bigger, less trustworthy number; 2.47s is the
# part of this that is actually accountable to specific, known, per-file
# steps.
#
# 2.47, not 1.33 -- close to double. Measure again once drive.files.move has
# real samples of its own, and once a full corpus (not one 70-minute window)
# has gone through.
MIGRATE_FILE_SECONDS = float(os.getenv("MIGRATE_FILE_SECONDS", "2.47"))

# What one migrated user costs beyond the file pool: the mailbox, metered
# per account whatever the pool asks for. Keeps the solver from answering
# "one enormous user" -- with no fixed cost, threads would always win.
# Seed figures are measured (1,445 messages + 482 events at ~3/sec);
# migration's are a stand-in until a real run is profiled.
SEED_FIXED_SECONDS = float(os.getenv("SEED_FIXED_SECONDS", "642"))
MIGRATE_FIXED_SECONDS = float(os.getenv("MIGRATE_FIXED_SECONDS", "600"))

# Files paced by the per-user pool, per user. The absolute number matters
# far less than its ratio to the fixed cost above -- that ratio is what
# decides where threads stop paying for themselves.
SEED_PACED_ITEMS = int(os.getenv("SEED_PACED_ITEMS", "2273"))
MIGRATE_PACED_ITEMS = int(os.getenv("MIGRATE_PACED_ITEMS", "2000"))


def best_shape(budget_mb: float, *, mb_fixed: int, mb_per_thread: int,
               latency_sec: float, ceiling_per_sec: float,
               paced_items: int, fixed_seconds: float,
               worker_cap: int, thread_cap: int = 16,
               margin: float = 1.3, min_workers: int = 1) -> dict:
    """The (workers, threads-per-user) pair that finishes soonest.

    Both numbers come out of the same RAM, and that is the whole problem:
    every thread added to a user is memory taken from running another user,
    and only the PRODUCT finishes a job. Sizing them separately -- users
    from a memory budget, threads from a frozen constant -- can never find
    the best pair, and did not: the seeder ran 30 users x 4 threads for 7.2
    hours where 17 x 12 finishes in 5.7.

    Modelled per user as

        paced_items / min(ceiling, threads / latency)  +  fixed_seconds

    `ceiling_per_sec` is Google's per-account limit; threads past
    ceiling x latency buy nothing and cost memory. `fixed_seconds` is the
    work this pool does not pace (a mailbox metered per account however
    many threads ask), which is what stops the answer running away to one
    enormous user.

    CPU is deliberately absent, for the reason recommend() gives at length:
    these pools wait on the network, and a core multiplier was twice
    measured to bind long before RAM did.
    """
    best = None
    for threads in range(1, max(1, thread_cap) + 1):
        per_user_mb = max(1, int((mb_fixed + mb_per_thread * threads) * margin))
        workers = min(worker_cap, int(budget_mb // per_user_mb))
        if workers < min_workers:
            # Past the point where even one more thread costs a whole user.
            break
        rate = min(ceiling_per_sec, threads / latency_sec) if latency_sec else ceiling_per_sec
        per_user_sec = (paced_items / rate if rate else float("inf")) + fixed_seconds
        if per_user_sec <= 0:
            continue
        throughput = workers / per_user_sec
        if best is None or throughput > best["throughput"]:
            best = {"workers": workers, "threads": threads,
                    "per_user_mb": per_user_mb,
                    "per_user_sec": per_user_sec, "throughput": throughput}
    if best is None:
        # A budget too small for even one single-threaded user. Give it one
        # anyway and let the caller's floor apply -- refusing to run is not
        # this function's call to make.
        best = {"workers": min_workers, "threads": 1,
                "per_user_mb": max(1, int((mb_fixed + mb_per_thread) * margin)),
                "per_user_sec": paced_items / max(ceiling_per_sec, 1e-9) + fixed_seconds,
                "throughput": 0.0}
    return best


def migrate_file_workers() -> int:
    """Concurrent file copies inside one migrated user.

    The same division as seed_leaf_workers, against the migration's own
    latency AND its own ceiling. It lands on 4, which is what this has
    always been -- but as an answer rather than a constant, so a measured
    MIGRATE_FILE_SECONDS moves it instead of contradicting the comment
    beside it.

    MIGRATE_WRITES_PER_SEC, never the seeding ceiling: sharing that one
    number meant a seed measurement silently rewrote migration's file
    concurrency, and a live run spent hours copying files serially for a
    reason no log line could have explained.
    """
    return max(1, min(12, round(MIGRATE_WRITES_PER_SEC * MIGRATE_FILE_SECONDS)))


def saturating_leaf_workers() -> int:
    """Threads that keep Drive's per-account ceiling fed at the observed
    latency. Pure arithmetic -- no probe, so it is safe at import time."""
    return max(1, round(DRIVE_WRITES_PER_SEC * SEED_LEAF_SECONDS))


def seed_shape(budget_mb: float | None = None) -> dict:
    """The seeder's (users, leaf threads) for this machine.

    One source of truth, because there were briefly two: recommend() solved
    the pair against the memory budget while corpus.py asked a standalone
    division, and on the live box they answered 14 and 12. Both callers go
    through here now, so a box cannot be sized for one shape and run
    another.

    Threads are capped at what saturates Drive's per-account ceiling at the
    observed latency -- past that the limiter binds and every extra thread
    is memory not spent on another user.
    """
    if budget_mb is None:
        budget_mb = cached_probe().ram_usable_gb * 1024
    return best_shape(
        budget_mb,
        # Payload in mb_fixed, not mb_per_thread: one upload buffer is
        # resident per USER in flight, and adding leaf threads does not add
        # more of them.
        mb_fixed=(SEED_CLIENT_SET_MB
                  + SEED_THREAD_CLIENT_MB * _seed_mail_workers()
                  + seed_payload_mb()),
        mb_per_thread=SEED_THREAD_CLIENT_MB,
        latency_sec=SEED_LEAF_SECONDS,
        ceiling_per_sec=DRIVE_WRITES_PER_SEC,
        paced_items=SEED_PACED_ITEMS,
        fixed_seconds=SEED_FIXED_SECONDS,
        worker_cap=SEED_HARD_CAP, thread_cap=saturating_leaf_workers(),
        min_workers=MIN_WORKERS)


def _seed_mail_workers() -> int:
    return max(1, int(os.getenv("SEED_MAIL_WORKERS", "4")))


def seed_leaf_workers() -> int:
    """Threads per user for leaf files, derived rather than frozen.

    Was 4, from a round trip "measured ~1.18s" against Drive's 3/sec. The
    arithmetic was right and the latency went stale: 5.4s on a live `huge`
    seed, because most leaves are Docs and Sheets created from uploaded text
    and Drive CONVERTS those. Those 4 threads delivered 0.74 writes/sec, a
    quarter of the ceiling the number existed to saturate, and users took 76
    minutes each.
    """
    return seed_shape()["threads"]


# Kept as a module-level name because callers and tests import it directly.
MB_PER_SEED_WORKER = mb_per_seed_worker()

# Above this fraction of swap in use, the machine is already trading disk for
# memory and more concurrency makes it strictly worse.
SWAP_DISTRESS = float(os.getenv("SWAP_DISTRESS", "0.60"))      # campaign F-memory sets 0: any swap in use is distress

# Drain trigger for the memory-pause watchdog (main.py). A hard floor (128 MB)
# plus a fraction of TOTAL RAM -- never of *usable* RAM, which shrinks as
# memory drains and would eventually sit below anything the machine can reach.
# That self-referential threshold is what made an earlier admission-gate design
# dead code on any host above ~2.5 GB.
PRESSURE_FLOOR_MB = float(os.getenv("PRESSURE_FLOOR_MB", "128"))      # campaign F-memory sets it above total RAM
PRESSURE_FLOOR_FRACTION = 0.05

# Ceiling on the per-USER worker pool -- the threads that each own one
# source/target user pair for the duration of that user's migration.
#
# Was 16, justified as "beyond this, Google's per-user quotas bind first".
# That premise is wrong for this pool, and the comment on SEED_HARD_CAP
# directly below has always said why: per-user limits bind when many workers
# act on behalf of the SAME account, and every worker here owns a DIFFERENT
# user, on both tenants. Those ceilings scale with the worker count instead
# of being shared by it -- the identical argument that gives the seeder 32.
# The premise does hold for the intra-user file pool, which is a separate
# knob (drive_file_workers) and keeps its own limit.
#
# What actually binds is the per-PROJECT quota, and that is no longer a
# guess: the adaptive limiter finds it and backs off when Google pushes
# back. Measured on a live from-scratch run, 16 workers sustained 1,374
# items/min at 52% CPU with both project limiters climbing freely past
# 690/s -- neither CPU nor quota was the constraint, only the number of
# users being worked at once.
#
# RAM still binds first on a small box: recommend() divides usable memory by
# mb_per_worker() before this cap is consulted, and memory pressure collapses
# the pool to MIN_WORKERS regardless.
# 48, not 32, and not because 48 is special: it is high enough that RAM
# becomes the binding term on any box this runs on, which is the term that
# is actually measured. Raising 16 -> 32 scaled throughput linearly on a
# live 818k-item run (1,000 -> 1,996 items/min) and left the box at 42% CPU
# with 51% idle, no quota pushback on either project limiter, and 2.16 GB
# free -- so nothing the cap was protecting was under any pressure at 32
# either. Each worker spends about a second per item waiting on a round
# trip, so concurrency buys throughput until something real binds.
#
# recommend() divides usable RAM by mb_per_worker() before consulting this,
# so a 3 GB box lands near 40 and a small one lands far below it. The cap
# only stops an enormous host from opening hundreds of delegated clients
# against one pair of tenants.
HARD_CAP = 48

# One migration process with every engine imported, before any worker: measured 41 MB
# on the VPS (ru_maxrss after `import main, drive_engine, gmail_engine`, 2026-10-11).
PROCESS_BASE_MB = 41
MAX_PROCESSES = 8


def _process_mb() -> int:
    return PROCESS_BASE_MB + MB_PER_WORKER


def auto_processes(r: "SystemResources | None" = None, concurrent_jobs: int = 1) -> int:
    """OS processes one pass can use: a core each (the interpreter lock holds a process to
    ~1 core), shared with the jobs already running, and never more than RAM can hold one
    worker in each."""
    r = r or probe()
    jobs = max(1, int(concurrent_jobs))
    cores = r.cpu_logical // jobs
    fit = int(r.ram_usable_gb * 1024 / jobs // _process_mb())
    return max(1, min(cores, fit, MAX_PROCESSES))


# A job mostly waits on Google (Drive copies on Google's side, mail by the DMS), so one core
# carries several; RAM is the real limit. SERVICES_MB is what is always resident beside the jobs,
# measured on l3novo 22 Dec 2026: API ~500 MB idle, dashboard + fleet ~70, one sign-in Chromium ~330.
JOBS_PER_CORE = 4
SERVICES_MB = 900


def auto_job_cap(r: "SystemResources | None" = None) -> int:
    """Jobs the whole box may run at once: what RAM holds after the always-on services, a process
    and a worker each, at most JOBS_PER_CORE a core (recommend() then splits RAM between them)."""
    r = r or probe()
    fit = int((r.ram_total_gb * 1024 - SERVICES_MB) // _process_mb())
    return max(1, min(r.cpu_logical * JOBS_PER_CORE, fit))

# The seeder gets a higher ceiling than HARD_CAP because the quota that
# sets HARD_CAP does not apply to it. HARD_CAP is about Google's PER-USER
# limits, which bind when many workers act on behalf of the same account.
# Every seeded user is a DIFFERENT account with its own 3 writes/sec Drive
# ceiling, so those limits scale with the worker count instead of being
# shared by it. What does bind is the per-PROJECT pool (~200 req/sec): at
# the 0.85 writes/sec/user this seeder actually sustains, 32 workers is
# ~27/sec, roughly 7x inside that pool.
SEED_HARD_CAP = 32
MIN_WORKERS = 1


@dataclass
class SystemResources:
    cpu_logical: int = 1
    cpu_physical: int = 1
    ram_total_gb: float = 0.0
    ram_usable_gb: float = 0.0       # what can be had without swapping
    swap_total_gb: float = 0.0
    swap_used_gb: float = 0.0
    platform: str = ""
    # Set when a cgroup limit is tighter than the host's own figures, which is
    # the normal case in a container and on many VPSes.
    container_limited: bool = False
    # True when ram_total_gb is a made-up number rather than a measurement.
    #
    # The unknown-platform branch assumes 4 GB so worker sizing has
    # something to divide by, which is the right call for sizing and the
    # wrong one for reporting: a node heartbeat carried that 4.0 to the
    # coordinator, where it rendered as this machine's RAM next to real
    # figures from real probes. A 16 GB laptop showing "4 GB RAM" is worse
    # than one showing nothing, because nothing invites a question and a
    # wrong number answers it.
    ram_estimated: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def swap_fraction(self) -> float:
        return (self.swap_used_gb / self.swap_total_gb) if self.swap_total_gb else 0.0

    @property
    def under_memory_pressure(self) -> bool:
        # A swapless host -- which most VPSes and every default container are
        # -- has swap_fraction 0 forever, so that first term never fires and
        # the whole heuristic used to rest on the `< 1.0` branch. It was tuned
        # on a macOS laptop *with* swap, where running out of memory means a
        # stall; without swap it means an OOM kill with no warning at all. So
        # a swapless machine gets a higher usable-memory floor instead: it has
        # nowhere to spill to, and the failure is fatal rather than slow.
        if self.swap_total_gb == 0.0:
            return self.ram_usable_gb < 1.5
        return self.swap_fraction >= SWAP_DISTRESS or self.ram_usable_gb < 1.0


# ----------------------------------------------------------------------
# cgroup awareness
#
# /proc/meminfo reports the *host's* memory and os.cpu_count() the host's
# cores, neither of which is the limit the process actually lives under once
# it is in a container or a cgroup-limited VPS. deploy_remote.py exists
# specifically to run this on a VPS, so this is the deployment path rather
# than an edge case -- and getting it wrong inverts the failure this module
# was written to prevent: it over-provisions, and instead of a swap stall you
# get an OOM kill.
# ----------------------------------------------------------------------
_CGROUP_V2_ROOT = "/sys/fs/cgroup"
_CGROUP_V1_MEM_MAX = "/sys/fs/cgroup/memory/memory.limit_in_bytes"
_CGROUP_V1_MEM_CUR = "/sys/fs/cgroup/memory/memory.usage_in_bytes"
_CGROUP_V1_CPU_QUOTA = "/sys/fs/cgroup/cpu/cpu.cfs_quota_us"
_CGROUP_V1_CPU_PERIOD = "/sys/fs/cgroup/cpu/cpu.cfs_period_us"

# An unlimited cgroup reports a sentinel rather than absence: "max" on v2, and
# on v1 a number so large it is really PAGE_COUNTER_MAX. Treat anything above
# this as no limit rather than as a machine with a petabyte of RAM.
_UNLIMITED_BYTES = 1 << 53


def _read_first(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return None


def _cgroup_v2_dirs() -> list[str]:
    """
    This process's own cgroup directory, then each ancestor up to the root.

    Reading /sys/fs/cgroup/memory.max directly finds the *root* cgroup, which
    is unlimited on every normal system -- so a process actually confined to
    512 MB read "max" and concluded it had the whole host. Verified against a
    live `systemd-run -p MemoryMax=512M`: the limit sat at
    /sys/fs/cgroup/system.slice/run-<id>.scope/memory.max and the root said
    "max".

    Ancestors are included because a limit set on a parent slice constrains
    this process just as hard as one set on its own leaf, and the effective
    limit is the tightest along that chain.
    """
    try:
        with open("/proc/self/cgroup", encoding="utf-8") as fh:
            rel = None
            for line in fh:
                parts = line.strip().split(":", 2)
                # "0::<path>" is the unified (v2) hierarchy.
                if len(parts) == 3 and parts[0] == "0":
                    rel = parts[2]
                    break
    except OSError:
        return [_CGROUP_V2_ROOT]
    if rel is None:
        return [_CGROUP_V2_ROOT]

    dirs, cur = [], rel.strip("/")
    while cur:
        dirs.append(os.path.join(_CGROUP_V2_ROOT, cur))
        cur = os.path.dirname(cur)
    dirs.append(_CGROUP_V2_ROOT)
    return dirs


def _parse_limit(raw: str | None) -> int | None:
    """A cgroup byte limit, or None when it is absent or means 'unlimited'."""
    if raw is None or raw == "max":
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    # v1 reports unlimited as PAGE_COUNTER_MAX -- a real, enormous number.
    # Believing it sizes the pool for a machine that does not exist.
    if value <= 0 or value >= _UNLIMITED_BYTES:
        return None
    return value


def _cgroup_memory_gb() -> tuple[float, float] | None:
    """(limit_gb, used_gb) from cgroup v2 or v1, or None if unlimited/absent."""
    tightest: int | None = None
    used_at_leaf: int = 0
    for i, d in enumerate(_cgroup_v2_dirs()):
        limit = _parse_limit(_read_first(os.path.join(d, "memory.max")))
        if limit is not None and (tightest is None or limit < tightest):
            tightest = limit
        if i == 0:
            # Usage is this cgroup's own, not an ancestor's: the headroom that
            # matters is our limit minus what we are already using.
            cur = _read_first(os.path.join(d, "memory.current"))
            try:
                used_at_leaf = int(cur) if cur is not None else 0
            except ValueError:
                used_at_leaf = 0

    if tightest is None:
        tightest = _parse_limit(_read_first(_CGROUP_V1_MEM_MAX))
        if tightest is None:
            return None
        cur = _read_first(_CGROUP_V1_MEM_CUR)
        try:
            used_at_leaf = int(cur) if cur is not None else 0
        except ValueError:
            used_at_leaf = 0

    return tightest / 1024**3, used_at_leaf / 1024**3


def _cgroup_cpu_count() -> float | None:
    """
    Effective CPU allowance from a cgroup quota, or None if unlimited.

    Same path rule as memory: the quota is on this process's own cgroup or an
    ancestor, never on the root, and the tightest along the chain wins.
    """
    tightest: float | None = None
    for d in _cgroup_v2_dirs():
        raw = _read_first(os.path.join(d, "cpu.max"))
        if raw is None:
            continue
        parts = raw.split()
        if len(parts) == 2 and parts[0] != "max":
            try:
                quota, period = int(parts[0]), int(parts[1])
            except ValueError:
                continue
            if period > 0 and quota > 0:
                cores = quota / period
                if tightest is None or cores < tightest:
                    tightest = cores
    if tightest is not None:
        return tightest
    quota_raw = _read_first(_CGROUP_V1_CPU_QUOTA)
    period_raw = _read_first(_CGROUP_V1_CPU_PERIOD)
    if quota_raw is None or period_raw is None:
        return None
    try:
        quota, period = int(quota_raw), int(period_raw)
    except ValueError:
        return None
    if quota <= 0 or period <= 0:      # -1 means unlimited
        return None
    return quota / period


def _visible_cpus() -> int:
    """
    Cores this process may actually run on.

    `os.cpu_count()` reports what the machine has, not what the process is
    allowed -- CPU pinning and cpuset cgroups both make those differ, and
    sizing a thread pool to cores you cannot use is how a "16 worker" run ends
    up contending on two.
    """
    try:
        return max(1, len(os.sched_getaffinity(0)))   # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return max(1, os.cpu_count() or 1)


def raise_file_limit() -> tuple[int, int] | None:
    """
    Lift the soft RLIMIT_NOFILE toward the hard limit.

    Each in-flight TLS connection is a file descriptor, and the per-thread
    service cache in auth.py multiplies that by the number of worker threads.
    The soft default is 256 on macOS and commonly 1024 on Linux -- low enough
    to reach, and when it is reached it arrives as a cascade of connection
    errors hours into a run, naming nothing that points at the real cause.

    Returns (before, after), or None where the platform has no such limit.
    Never raises: this runs during startup and a failure to tune must not stop
    a migration that would otherwise work.
    """
    try:
        import resource as _rlimit
    except ImportError:      # not POSIX
        return None
    try:
        soft, hard = _rlimit.getrlimit(_rlimit.RLIMIT_NOFILE)
        if soft >= hard and hard != _rlimit.RLIM_INFINITY:
            return soft, soft
        target = hard if hard != _rlimit.RLIM_INFINITY else max(soft, 8192)
        _rlimit.setrlimit(_rlimit.RLIMIT_NOFILE, (target, hard))
        return soft, target
    except (ValueError, OSError, AttributeError):
        return None


def _run(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=10).stdout
    except Exception:  # noqa: BLE001 - probing must never raise
        logging.getLogger(__name__).debug("ignored an error", exc_info=True)
        return ""


def _probe_macos(r: SystemResources) -> None:
    logical = int(_run(["sysctl", "-n", "hw.logicalcpu"]).strip() or 0)
    if not logical:
        # `sysctl` is unavailable in some sandboxed macOS processes even
        # though sysconf can read the same host facts without spawning a
        # child. Keeping the fallback here also prevents a false one-core
        # admission cap when the probe itself is otherwise usable.
        logical = os.cpu_count() or 1
    r.cpu_logical = max(1, logical)
    physical = int(_run(["sysctl", "-n", "hw.physicalcpu"]).strip() or 0)
    r.cpu_physical = max(1, physical or min(r.cpu_logical, (r.cpu_logical + 1) // 2))
    total = int(_run(["sysctl", "-n", "hw.memsize"]).strip() or 0)
    if not total:
        try:
            total = int(os.sysconf("SC_PHYS_PAGES")) * int(os.sysconf("SC_PAGE_SIZE"))
        except (OSError, ValueError, AttributeError):
            total = 0
    r.ram_total_gb = total / 1024**3

    # `Pages free` alone is misleading on macOS -- it keeps very little truly
    # free and reclaims from inactive/purgeable/speculative on demand. Those
    # are available without swapping; compressed pages are not.
    page, free, inactive, purgeable, spec = 4096, 0, 0, 0, 0
    for line in _run(["vm_stat"]).splitlines():
        digits = "".join(ch for ch in line.split(":")[-1] if ch.isdigit())
        if "page size of" in line:
            page = int(digits) if digits else 4096
        elif not digits:
            continue
        elif line.startswith("Pages free"):
            free = int(digits)
        elif line.startswith("Pages inactive"):
            inactive = int(digits)
        elif line.startswith("Pages purgeable"):
            purgeable = int(digits)
        elif line.startswith("Pages speculative"):
            spec = int(digits)
    r.ram_usable_gb = (free + inactive + purgeable + spec) * page / 1024**3

    # "total = 6144.00M  used = 5324.81M  free = 819.19M"
    for part in _run(["sysctl", "-n", "vm.swapusage"]).split():
        pass
    swap = _run(["sysctl", "-n", "vm.swapusage"])
    for key, attr in (("total", "swap_total_gb"), ("used", "swap_used_gb")):
        marker = f"{key} = "
        if marker in swap:
            val = swap.split(marker, 1)[1].split()[0]
            mult = 1024 if val.endswith("G") else 1
            try:
                setattr(r, attr, float(val.rstrip("MG")) * mult / 1024)
            except ValueError:
                pass


def _probe_linux(r: SystemResources) -> None:
    r.cpu_logical = _visible_cpus()
    try:
        with open("/proc/cpuinfo", encoding="utf-8") as fh:
            cores = {ln.split(":")[1].strip() for ln in fh
                     if ln.startswith("core id")}
        r.cpu_physical = len(cores) or r.cpu_logical
    except OSError:
        r.cpu_physical = r.cpu_logical

    info = {}
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                info[key] = int(rest.split()[0]) / 1024**2   # kB -> GB
    except OSError:
        info = {}
    r.ram_total_gb = info.get("MemTotal", 0.0)
    # MemAvailable is the kernel's own estimate and better than free+cached.
    r.ram_usable_gb = info.get("MemAvailable", info.get("MemFree", 0.0))
    r.swap_total_gb = info.get("SwapTotal", 0.0)
    r.swap_used_gb = r.swap_total_gb - info.get("SwapFree", 0.0)

    # A cgroup limit overrides the host figures whenever it is tighter. Only
    # tighter: a cgroup can restrict what this process may use, never grant it
    # more than the machine has, so taking the minimum is always right.
    cg_mem = _cgroup_memory_gb()
    if cg_mem is not None:
        limit_gb, used_gb = cg_mem
        if r.ram_total_gb == 0.0 or limit_gb < r.ram_total_gb:
            r.container_limited = True
            r.ram_total_gb = limit_gb
            # MemAvailable is the host's; inside a cgroup the headroom that
            # matters is limit minus this cgroup's own usage. Reporting the
            # host's free memory here is precisely how a 512 MB container
            # decides it has 60 GB to play with.
            r.ram_usable_gb = max(0.0, limit_gb - used_gb)
            r.notes.append(
                f"cgroup memory limit {limit_gb:.2f} GB (host reports "
                f"{info.get('MemTotal', 0.0):.1f} GB); sizing to the limit")

    cg_cpu = _cgroup_cpu_count()
    if cg_cpu is not None:
        effective = max(1, int(cg_cpu))
        if effective < r.cpu_logical:
            r.container_limited = True
            r.notes.append(
                f"cgroup CPU quota {cg_cpu:.2f} cores (host shows "
                f"{r.cpu_logical}); sizing to the quota")
            r.cpu_logical = effective
            r.cpu_physical = min(r.cpu_physical, effective)


# Raised once, at import, and remembered so describe() can report it.
#
# At import rather than on demand because the limit has to be lifted before
# anything opens a connection, and every entry point (main, webui, tui, the
# standalone scripts) reaches this module through config._auto() during
# Settings construction -- which happens before any engine exists. A tuple of
# (before, after), or None where the platform has no such limit.
_FD_LIMIT_RESULT: tuple[int, int] | None = raise_file_limit()


def _probe_windows(r: SystemResources) -> None:
    """Real figures from GlobalMemoryStatusEx.

    ctypes, so no dependency: requirements.txt is stdlib-plus-google-client
    for the migration engines on purpose, and a worker node installs exactly
    that. Before this, win32 fell through to the unknown-platform branch and
    reported an assumed 4 GB.

    Page file is deliberately not reported as swap. Windows commits rather
    than swaps, so ullTotalPageFile minus physical is not the same quantity
    Linux calls swap, and putting it in that field would make the two
    platforms look comparable when they are not.
    """
    import ctypes

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    r.cpu_logical = r.cpu_physical = _visible_cpus()
    m = MEMORYSTATUSEX()
    m.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
        r.ram_estimated = True
        r.notes.append("GlobalMemoryStatusEx failed; assuming 4 GB usable")
        r.ram_total_gb = r.ram_usable_gb = 4.0
        return
    r.ram_total_gb = m.ullTotalPhys / 1e9
    r.ram_usable_gb = m.ullAvailPhys / 1e9


def probe() -> SystemResources:
    r = SystemResources(platform=sys.platform)
    try:
        if sys.platform == "darwin":
            _probe_macos(r)
        elif sys.platform.startswith("linux"):
            _probe_linux(r)
        elif sys.platform == "win32":
            _probe_windows(r)
        else:
            r.cpu_logical = r.cpu_physical = _visible_cpus()
            r.ram_estimated = True
            r.notes.append(f"no memory probe for {sys.platform}; assuming 4 GB usable")
            r.ram_total_gb = r.ram_usable_gb = 4.0
            r.ram_total_gb = r.ram_usable_gb = 4.0
    except Exception as exc:  # noqa: BLE001
        r.notes.append(f"probe failed ({exc}); using conservative defaults")
    if r.cpu_logical < 1:
        r.cpu_logical = _visible_cpus()
    return r


def pressure_severe(resources: SystemResources) -> bool:
    """
    True when the machine is close to catastrophic memory failure.

    Single-sample predicate; the watchdog in main.py applies the sustained-N
    rule on top. A host with swap signals distress through swap use -- that is
    where its memory goes when it runs out. A swapless host, the production
    path, has nowhere to spill and low usable RAM is fatal, so it gets a hard
    floor: max(128 MB, 5% of TOTAL RAM). The floor is computed once from total
    RAM so it cannot shrink as memory drains.
    """
    if resources.swap_total_gb > 0:
        return resources.swap_fraction >= SWAP_DISTRESS
    floor_gb = max(PRESSURE_FLOOR_MB / 1024.0,
                   PRESSURE_FLOOR_FRACTION * resources.ram_total_gb)
    return resources.ram_usable_gb < floor_gb


_probe_cache: SystemResources | None = None
_probe_cache_until = 0.0


def cached_probe(ttl: float = 3.0) -> SystemResources:
    """
    probe() with a short TTL, for the watchdog's ~2 s polling loop.

    probe() shells out to sysctl/vm_stat on macOS and re-reads /proc on Linux;
    recomputing it every loop is wasteful and a 2-5 s old snapshot is plenty
    for a drain decision. Single global, single reader (the watchdog); a stale
    read is harmless and a duplicate probe is harmless, so no lock is needed.
    """
    global _probe_cache, _probe_cache_until
    now = time.monotonic()
    if _probe_cache is None or now >= _probe_cache_until:
        _probe_cache = probe()
        _probe_cache_until = now + ttl
    return _probe_cache


def recommend(r: SystemResources | None = None,
              concurrent_jobs: int = 1) -> dict:
    """
    Worker counts this machine can actually sustain.

    CPU is not part of this calculation at all. The pools are I/O-bound
    (each worker mostly waits on the network, not the CPU), and Google's own
    Drive migration guidance recommends distributing work across many
    per-user workers (10-50) precisely because the real ceiling is per-user
    API quota, not compute. A core-count multiplier used to cap this anyway
    -- x2, then x4 after x2 still bound before RAM or HARD_CAP got a say --
    and live evidence showed x4 was *still* too conservative: an 8-worker
    run this sized itself (2 logical cores x4) on a 2-core VPS sustained
    under 7% CPU for a full 9-hour, 40-user run. CPU was never close to
    binding; the multiplier was just guessing, and guessing wrong in the
    same direction twice is a sign the axis itself doesn't belong here. The
    two real limits now: usable RAM (a genuine OOM risk on a swapless box,
    not something to estimate away) and HARD_CAP (the point past which
    Google's own per-user quota binds regardless of what the hardware could
    otherwise sustain -- the actual API limit this is meant to respect).
    """
    r = r or cached_probe()   # Settings() asks once per auto field; one /proc read covers all

    # Share the machine when more than one migration is running.
    #
    # Every number below is derived from usable RAM on the assumption that
    # this job owns the box -- which is exactly why job_admission capped
    # concurrency at one. Two tenants each sizing a full pool against the
    # same 2.8 GB is not two migrations, it is the swap stall this module
    # exists to prevent, twice. Dividing the budget is what makes raising
    # that cap safe rather than optimistic.
    #
    # Ceil, not floor, on the divisor: three jobs on a nine-worker box get
    # three each, and a box that can only support one worker still gets one
    # per job rather than zero.
    jobs = max(1, int(concurrent_jobs))
    budget_mb = (r.ram_usable_gb * 1024) / jobs

    # Users and threads-per-user solved TOGETHER, because they come out of
    # the same RAM and only their product finishes a job. Sizing them
    # separately -- users from the budget, threads from a frozen 4 -- could
    # never find the best pair, and did not: 30 users x 4 threads took 7.2
    # hours where the solver's 18 x 11 finishes in 5.4.
    seed = seed_shape(budget_mb)
    by_ram = int(budget_mb // MB_PER_WORKER)
    workers = max(MIN_WORKERS, min(by_ram, HARD_CAP))

    why = []
    if r.under_memory_pressure:
        # More concurrency here does not go faster, it goes to swap. This is
        # the case that produced 30 minutes of socket timeouts.
        workers = MIN_WORKERS
        why.append(
            f"machine is under memory pressure "
            f"({r.ram_usable_gb:.1f} GB usable, swap {r.swap_fraction * 100:.0f}% used) "
            f"— holding at {MIN_WORKERS} worker to avoid swap stalls that surface "
            f"as socket timeouts"
        )
    elif by_ram < HARD_CAP:
        why.append(f"memory-bound: {budget_mb / 1024:.1f} GB budget"
                   + (f" ({r.ram_usable_gb:.1f} GB usable / {jobs} concurrent "
                      f"jobs)" if jobs > 1 else " usable")
                   + " / "
                   f"{MB_PER_WORKER} MB per worker = {by_ram}")
    else:
        # Say the split happened even when it was not the binding constraint.
        #
        # Once MB_PER_WORKER dropped to its real measured value, RAM stopped
        # binding on any ordinary box and this branch started answering every
        # question -- including "did my second tenant halve the first one's
        # pool?" -- with a sentence about Google's quotas that never mentions
        # sharing at all. The split is still being applied; it just stopped
        # being what decided the number, and those are different facts.
        why.append(
            f"capped at {HARD_CAP}; each worker owns a different user, so "
            f"what binds past this is the per-project quota, which the "
            f"adaptive limiter paces")
        if jobs > 1:
            why.append(f"{budget_mb / 1024:.1f} GB budget "
                       f"({r.ram_usable_gb:.1f} GB usable / {jobs} concurrent jobs) "
                       f"would have allowed {by_ram}")

    return {
        "user_workers": workers,
        # Sized independently of user_workers -- see MB_PER_SEED_WORKER and
        # SEED_HARD_CAP for why both of that figure's inputs are wrong for
        # the seeder. Still held at MIN_WORKERS under real memory pressure:
        # a swapping box is slower at any concurrency, whatever the job.
        "seed_workers": (
            MIN_WORKERS if r.under_memory_pressure
            else max(MIN_WORKERS, min(seed["workers"], SEED_HARD_CAP))
        ),
        # Threads inside one seeded user, chosen with the user count above
        # rather than frozen beside it.
        "seed_leaf_workers": (2 if r.under_memory_pressure
                              else seed["threads"]),
        # Requests/sec per user. Was 8.0/4.0 -- Google's own Drive migration
        # guidance recommends sustained writes around 3 requests/sec/account;
        # 8 ran hotter than that, spending Drive's per-user write quota on
        # requests that just come back as 429/rateLimitExceeded and get
        # retried anyway. 3.0 tracks the documented rate directly; halved
        # under memory pressure for the same reason the worker count drops
        # then -- a machine already struggling should not also be racing to
        # fill a retry queue.
        "per_user_qps": 3.0 if not r.under_memory_pressure else 1.5,
        # Concurrent file copies *inside* one user. 4 is where the write
        # ceiling binds: ~3 target-account writes per file against 3/sec
        # needs about that many in flight to keep the limiter fed while each
        # waits on its round trip.
        #
        # Halved under memory pressure because in download_upload mode this
        # multiplies: peak buffer is user_workers x drive_file_workers x
        # download_chunk_bytes, and a machine already swapping is exactly the
        # one that turns extra buffers into the socket timeouts this module
        # exists to prevent. server_side streams no bytes through the host
        # and does not care, but the budget has to hold for the worse mode.
        # Derived from the same division as the seeder's, against the
        # migration's own latency: enough in flight to keep Drive's
        # per-account ceiling fed while each request waits on its round
        # trip. Came out 4 -- 3/sec x an assumed 1.33s -- for the same
        # reason the seeder's own number went stale: nobody had measured it
        # either, only backed it out algebraically from the worker count it
        # then justified. Now measured against a live server_side run (see
        # MIGRATE_FILE_SECONDS's own comment): 2.47s, and it comes out 7.
        #
        # Not run through best_shape, deliberately: that solver trades
        # threads against users, which is only honest where threads cost
        # memory. Here they largely do not. MB_PER_WORKER is measured (50 MB
        # a worker on a live 9-worker run at 4 threads) and server_side
        # transfer streams no bytes through the host at all, so charging
        # each thread a chunk buffer would halve migration concurrency on
        # arithmetic that contradicts the measurement.
        "drive_file_workers": (migrate_file_workers()
                               if not r.under_memory_pressure else 2),
        # Same shape as drive_file_workers: concurrency inside one user,
        # halved when the box is already trading memory for disk.
        "mail_workers": 4 if not r.under_memory_pressure else 2,
        "reason": "; ".join(why),
        # The seed pool is sized on different inputs (MB_PER_SEED_WORKER,
        # SEED_HARD_CAP), so it needs its own sentence. Reusing `reason`
        # printed the self-contradicting "Workers: 32 (memory-bound: ... = 9)"
        # -- the count from one model, the explanation from the other.
        # Describes the shape actually chosen, not a division nobody
        # performed. It quoted MB_PER_SEED_WORKER -- the cost at the
        # SATURATING thread count -- while the pool was sized on the cost of
        # the count best_shape picked, so it printed "16 workers ... = 14".
        # That is the same self-contradiction the comment above this warns
        # about, reintroduced from the other side.
        "seed_reason": (
            why[0] if r.under_memory_pressure else
            (f"{seed['workers']} users x {seed['threads']} threads: the "
             f"fastest pair that fits {budget_mb / 1024:.1f} GB"
             + (f" ({r.ram_usable_gb:.1f} GB usable / {jobs} concurrent jobs)"
                if jobs > 1 else " usable")
             + f" at {seed['per_user_mb']} MB per user"
             if seed["workers"] < SEED_HARD_CAP
             else f"capped at {SEED_HARD_CAP}; each seeded user is a separate "
                  f"account with its own write ceiling, so the per-project "
                  f"quota binds before the per-user one")),
        "resources": r,
    }


def describe() -> str:
    rec = recommend()
    r: SystemResources = rec["resources"]
    where = r.platform + (" (cgroup-limited)" if r.container_limited else "")
    swap = (f"{r.swap_used_gb:.1f} / {r.swap_total_gb:.1f} GB "
            f"({r.swap_fraction * 100:.0f}% used)"
            if r.swap_total_gb else
            "none — no spill space, so memory exhaustion is an OOM kill")
    # Built before the list rather than inline: nested quotes inside an
    # f-string expression need 3.12+, and the VPS builds its venv from the
    # host python, which is 3.10.
    fds = _FD_LIMIT_RESULT
    if fds is None:
        fd_line = "not tunable on this platform"
    elif fds[1] > fds[0]:
        fd_line = f"{fds[0]} -> {fds[1]} (soft limit raised)"
    else:
        fd_line = f"{fds[0]} (already at the hard limit)"

    lines = [
        f"  platform      {where}",
        f"  cores         {r.cpu_physical} physical / {r.cpu_logical} logical",
        f"  memory        {r.ram_total_gb:.1f} GB total, "
        f"{r.ram_usable_gb:.1f} GB usable without swapping",
        f"  swap          {swap}",
        f"  open files    {fd_line}",
        "",
        f"  workers       {rec['user_workers']}",
        f"  per-user QPS  {rec['per_user_qps']}",
        f"  because       {rec['reason']}",
    ]
    for note in r.notes:
        lines.append(f"  note          {note}")
    if r.under_memory_pressure:
        lines += [
            "",
            "  This machine is already trading memory for disk. Seeding or",
            "  migrating will work, but slowly, and adding workers makes it",
            "  worse rather than faster. Closing other applications is worth",
            "  more here than any setting.",
        ]
    return "\n".join(lines)


if __name__ == "__main__":
    print(describe())
