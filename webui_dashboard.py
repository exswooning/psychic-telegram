"""Operator dashboard: the data the TUI reads, served to the page (moved out of webui.py by concern, 16 Dec 2026).

Functions only: classes and state stay in webui and every one of its names is reached through `core`, so a test
that monkeypatches webui still reaches them. Imported by webui where this section was."""
from __future__ import annotations

import job_admission
import json
import os
import time

import webui as core


def _services_in_ledger(account_id: int | None) -> set:
    """Which optional services this migration actually moved something for.

    A verification pass must check what was DONE, not what the toggles
    happen to say now. Live: a reconcile over a run that had migrated 4,975
    contacts and 3,980 tasks reported

        note: contacts requested but MIGRATE_CONTACTS is off -- skipping.
        note: tasks requested but MIGRATE_TASKS is off -- skipping.

    and went on to compare three services out of six. The toggles default
    those off, and they had never been turned on in this process -- so the
    fidelity check silently covered half the migration while presenting
    itself as the fidelity check.
    """
    conn = core._db_conn(account_id)
    if conn is None:
        return set()
    found = set()
    try:
        for svc, types in core._SERVICE_ITEMS.items():
            marks = ",".join("?" * len(types))
            row = conn.execute(
                f"SELECT 1 FROM audit_log WHERE item_type IN ({marks}) "
                "AND status='SUCCESS' LIMIT 1", types).fetchone()
            if row:
                found.add(svc)
    except Exception as exc:      # noqa: BLE001 - never block an action
        core.log.warning("could not read services from the ledger: %r", exc)
    finally:
        conn.close()
    return found


def _service_env(account_id: int | None = None,
                 from_ledger: bool = False) -> dict:
    """gcloud_env(), plus the per-user service toggles made explicit.

    from_ledger unions in whatever the ledger proves was migrated, so a
    verification pass covers the run it is verifying rather than the
    checkboxes someone last touched.
    """
    env = core.gcloud_env()
    on = {k for k, v in core._RUN_STATE["services"].items() if v}
    if from_ledger:
        on |= core._services_in_ledger(account_id)
    for key, flag in (("chat", "MIGRATE_CHAT"), ("contacts", "MIGRATE_CONTACTS"),
                      ("tasks", "MIGRATE_TASKS")):
        env[flag] = "true" if key in on else "false"
    return env


def _db_conn(account_id: int | None = None):
    """A read-only connection to one account's resume ledger, or None.

    Every SPA payload below opens the ledger through here, so an account
    threaded to this call scopes all of them at once. None keeps the
    operator's env.sh ledger, which is what the SSH-tunnel path reads.
    """
    import sqlite3

    from config import Settings

    path = Settings(account_id=account_id).db_path
    if not os.path.exists(path):
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def _serialize_snapshot(snap) -> dict:
    return {
        "users": [{
            "source": u.source, "target": u.target, "status": u.status,
            "drive_done": u.drive_done, "drive_failed": u.drive_failed,
            "drive_skipped": u.drive_skipped,
            "mail_done": u.mail_done, "mail_failed": u.mail_failed,
            "mail_skipped": u.mail_skipped,
            "cal_done": u.cal_done, "cal_failed": u.cal_failed,
            "acl_failed": u.acl_failed, "bytes_moved": u.bytes_moved,
            "exp_drive": u.exp_drive, "exp_mail": u.exp_mail,
            "gb_today": u.gb_today,
            "done": u.done, "failed": u.failed,
            "expected": u.expected, "fraction": u.fraction,
        } for u in snap.users],
        "failures": snap.failures,
        "totals": snap.totals,
        "collected_at": snap.collected_at,
        "error": snap.error,
    }


def snapshot_payload(account_id: int | None = None) -> dict:
    """The TUI snapshot plus the launch toggles, for the page's poll loop."""
    import sqlite3

    import tui
    from config import Settings

    conn = core._db_conn(account_id)
    if conn is None:
        return {"error": "no database yet — run init-db or create identities.csv",
                "toggles": dict(core._RUN_STATE), "snapshot": None}
    try:
        snap = tui.collect_snapshot(conn, Settings(account_id=account_id).effective_upload_cap())
    except sqlite3.Error as exc:
        return {"error": f"db read error: {exc}",
                "toggles": dict(core._RUN_STATE), "snapshot": None}
    finally:
        conn.close()
    return {"error": "", "toggles": dict(core._RUN_STATE),
            "snapshot": core._serialize_snapshot(snap)}


def identities_payload(account_id: int | None = None) -> dict:
    """Every identity_map row, for the Identities page.

    The legacy dashboard's own identities tab called this route and
    /api/identities/save below, but neither ever existed server-side --
    both 404'd. Built for real here rather than porting that dead behavior.
    """
    import sqlite3

    conn = core._db_conn(account_id)
    if conn is None:
        return {"error": "no database yet — run init-db or create identities.csv",
                "rows": []}
    try:
        rows = conn.execute(
            "SELECT source_email, target_email, entity_type, status "
            "FROM identity_map ORDER BY source_email").fetchall()
    except sqlite3.Error as exc:
        return {"error": f"db read error: {exc}", "rows": []}
    finally:
        conn.close()
    out = [dict(r) for r in rows]
    # Several sources sharing one target is consolidation -- leavers into an
    # archive, duplicate accounts merged. The schema has always allowed it
    # (source_email is the key, target_email is not unique) and the engine
    # nests each source's tree under a folder named for them, but nothing
    # ever showed that it was happening, so a typo in a target address and a
    # deliberate merge looked identical.
    counts: dict[str, int] = {}
    for r in out:
        t = (r.get("target_email") or "").lower()
        counts[t] = counts.get(t, 0) + 1
    for r in out:
        r["mergedInto"] = counts.get((r.get("target_email") or "").lower(), 0) > 1
    return {"error": "", "rows": out,
            "merges": {t: n for t, n in counts.items() if n > 1}}


def next_actions_payload(account_id: int | None = None) -> dict:
    """What to do now, from the ledger. Read-only.

    Its own error channel: a panel that answers "what should I do?" with
    silence reads as "nothing", which is the one answer it must never give
    by accident.
    """
    from config import Settings as _S
    import next_actions

    try:
        st = _S(account_id=account_id) if account_id else _S()
        conn = core._db_conn(account_id)
        if conn is None:
            return {"error": "no ledger yet -- run init-db", "items": []}
        conn.close()
        from db import MigrationDB
        return {"error": "", "items": next_actions.assess(MigrationDB(st.db_path), st)}
    except Exception as exc:      # noqa: BLE001
        return {"error": str(exc)[:200], "items": []}


def licences_payload(side: str = "target",
                     account_id: int | None = None) -> dict:
    """Who holds which licence, and what this tenant has to give.

    An unlicensed target account accepts almost nothing, and the migration
    then fails per user with errors that never say "licensing" -- so the
    answer belongs on screen next to the identity map, before a run, rather
    than in the failures afterwards.

    `assignable` is what the tenant is actually using: SKUs are listed from
    the live assignments rather than from the full catalogue, because
    offering an operator a SKU this customer has no seats for produces a
    confident 412 at the worst moment.
    """
    from config import Settings as _S
    import tenant_inventory

    st = _S(account_id=account_id) if account_id else _S()
    by_email, err = tenant_inventory.licenses(st, side)
    seen: dict[str, int] = {}
    for sku in by_email.values():
        seen[sku] = seen.get(sku, 0) + 1
    return {
        "side": side,
        "error": err,
        "byEmail": by_email,
        "assignable": [
            {"skuId": sku, "name": tenant_inventory.SKU_NAMES.get(sku, sku),
             "inUse": n}
            for sku, n in sorted(seen.items(), key=lambda kv: -kv[1])
        ],
        "unlicensed": sorted(e for e, v in by_email.items() if not v),
    }


def storage_summary_payload(account_id: int | None = None) -> dict:
    """What "full" would even mean for this tenant, before anyone fills it.

    Built for the Top Up panel's "fill until full" control: an operator
    picking a percentage deserves to see what it is a percentage OF. Per
    licence SKU, not per account -- a domain with a mixed licence roster
    has one real storage ceiling per SKU, and querying all 300 accounts to
    say the same three numbers three hundred times would be the one call
    per user this function's own sibling (licences_payload) specifically
    avoids.

    SOURCE only: seeding, and therefore topping up, only ever touches the
    source tenant -- see SeedTopUp.tsx's own comment on why.
    """
    from config import Settings as _S
    import tenant_inventory
    from auth import AuthManager

    st = _S(account_id=account_id) if account_id else _S()
    by_email, err = tenant_inventory.licenses(st, "source")
    if err == "tenant not configured":
        err = ("this account has no SOURCE tenant set up (only a target), "
               "so there is nothing here to seed or fill -- top-up only "
               "ever writes to the source side")
    if err:
        return {"error": err, "skus": []}

    # One representative email per SKU -- first occurrence, stable ordering
    # so the same SKU does not silently point at a different sample user
    # between two calls.
    first_email: dict[str, str] = {}
    for email, sku in by_email.items():
        if sku and sku not in first_email:
            first_email[sku] = email

    try:
        auth = AuthManager(st)
    except Exception as exc:      # noqa: BLE001
        return {"error": str(exc)[:200], "skus": []}

    skus = []
    total = sum(1 for v in by_email.values() if v)
    for sku, email in first_email.items():
        # limitBytes is ONE ACCOUNT'S share, from its licence. poolBytes is
        # what Drive itself reports as the limit, which for a pooled tenant is
        # the whole tenant's storage and the same number for every user --
        # 300 Business Starter accounts report 9,000 GB, not 30. Filling to a
        # percentage of THAT sent every account after the entire pool.
        entry = {"skuId": sku, "name": tenant_inventory.SKU_NAMES.get(sku, sku),
                 "accounts": sum(1 for v in by_email.values() if v == sku),
                 "sampleUser": email, "limitBytes":
                 tenant_inventory.SKU_STORAGE_BYTES.get(sku),
                 "poolBytes": None, "error": ""}
        try:
            drive = auth.source_drive(email)
            about = drive.about().get(fields="storageQuota").execute()
            limit = (about.get("storageQuota") or {}).get("limit")
            # Absent, not 0: an unlimited-storage plan reports no limit at
            # all, which is a different fact from "zero bytes allowed" and
            # must not render as either.
            entry["poolBytes"] = int(limit) if limit else None
            # A licence not in the table is not guessed at -- except the one
            # case that is exact: the only licence in the tenant, so the pool
            # divided by every account is that licence's share.
            if entry["limitBytes"] is None and entry["poolBytes"] \
                    and len(first_email) == 1 and total:
                entry["limitBytes"] = entry["poolBytes"] // total
        except Exception as exc:      # noqa: BLE001 - one SKU's failure
            # must not blank the panel for every other SKU in the mix.
            entry["error"] = str(exc)[:160]
        skus.append(entry)
    return {"error": "", "skus": skus}


def licence_preflight(account_id: int | None = None) -> dict:
    """Will the target run out of licences before the migration finishes?

    Asked BEFORE a run, because afterwards it is unrecognisable. An
    unlicensed account has no Drive and no Gmail, and Google says so with
    401 "Active session is invalid. Error code: 4" and 400 "Mail service
    not enabled" -- neither of which contains the word licence. Live, a
    tenant holding 201 accounts against 200 seats produced exactly that,
    twice, and was read as an outage both times.

    The comparison is per PAIR, not per tenant: what matters is whether the
    specific target address a source user is mapped to holds a licence, not
    whether the tenant has seats somewhere. Seats-in-total is not readable
    at all without the Reseller API, which a directly-managed customer does
    not have -- so this counts what IS knowable and never guesses at the
    rest.
    """
    import tenant_inventory
    from config import Settings as _S

    st = _S(account_id=account_id) if account_id else _S()
    src_by_email, src_err = tenant_inventory.licenses(st, "source")
    tgt_by_email, tgt_err = tenant_inventory.licenses(st, "target")

    pairs: list[tuple[str, str]] = []
    try:
        from db import MigrationDB
        # Plain read, no `with`: sqlite3's connection context manager opens a
        # transaction, and this must not take a write lock on a ledger a
        # migration may be running against.
        pairs = [(r["source_email"], r["target_email"])
                 for r in MigrationDB(st.db_path).conn.execute(
                     "SELECT source_email, target_email FROM identity_map "
                     "WHERE entity_type='user'")]
    except Exception as exc:      # noqa: BLE001 - advisory, never blocking
        return {"error": f"could not read the identity map: {str(exc)[:160]}",
                "pairs": 0}

    # Lower-cased on both sides: the Licensing API answers with whatever
    # case the account was created in, the ledger with whatever was typed.
    tgt_licensed = {e.lower() for e, sku in tgt_by_email.items() if sku}
    src_licensed = {e.lower() for e, sku in src_by_email.items() if sku}

    unlicensed_targets = sorted(
        {t for _, t in pairs if t and t.lower() not in tgt_licensed})
    # Several source users already pointed at one target: the merge is not a
    # hypothetical remedy, it is a thing this ledger may already be doing.
    per_target: dict[str, int] = {}
    for _, t in pairs:
        per_target[t.lower()] = per_target.get(t.lower(), 0) + 1
    merged = {t: n for t, n in per_target.items() if n > 1}

    return {
        "pairs": len(pairs),
        "sourceLicensed": len(src_licensed),
        "targetLicensed": len(tgt_licensed),
        # The number that decides the warning: pairs whose TARGET cannot
        # receive anything today.
        "shortfall": len(unlicensed_targets),
        "unlicensedTargets": unlicensed_targets[:200],
        "mergedTargets": [{"target": t, "sources": n}
                          for t, n in sorted(merged.items(), key=lambda kv: -kv[1])[:50]],
        "sourceDomain": st.source_domain, "targetDomain": st.target_domain,
        # Reported, not raised: this needs a scope most tenants have never
        # granted, and a panel that cannot read licences must say so rather
        # than render a confident zero.
        "sourceError": src_err, "targetError": tgt_err,
    }


def save_identity_pair(source_email: str, target_email: str) -> dict:
    """Append one hand-entered source->target pair to identities.csv.

    Additive only: identities.csv is what init_db/init_db_auto read from
    (see ACTIONS above), so a pair added here takes effect the next time
    either of those actions runs -- this never writes to identity_map
    directly, keeping "what init-db will load" and "what is already
    loaded" the same one honest source of truth.
    """
    import csv

    source_email = source_email.strip().lower()
    target_email = target_email.strip().lower()
    if not source_email or "@" not in source_email:
        return {"ok": False, "error": "source_email must be a real address"}
    if not target_email or "@" not in target_email:
        return {"ok": False, "error": "target_email must be a real address"}

    path = core.IDENTITIES_CSV_PATH
    existing = core.read_identity_csv_domains_safe(path)
    if any(r["source_email"].lower() == source_email for r in existing):
        return {"ok": False, "error": f"{source_email} is already in identities.csv"}

    is_new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        if is_new:
            writer.writerow(["source_email", "target_email"])
        writer.writerow([source_email, target_email])
    return {"ok": True, "total": len(existing) + 1}


def read_identity_csv_domains_safe(path: str) -> list[dict]:
    """Same shape as main.py's read_identity_csv_domains, without importing
    main.py itself (a large CLI module) just for this one helper)."""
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


def spa_users_payload(account_id: int | None = None) -> dict:
    """User[] for migration-webui, read-only from the ledger. See webui_spa.py."""
    import sqlite3

    import webui_spa
    from config import Settings

    conn = core._db_conn(account_id)
    if conn is None:
        return {"error": "no database yet — run init-db or create identities.csv",
               "users": []}
    try:
        return {"error": "", "users": webui_spa.users_payload(
            conn, Settings(account_id=account_id).effective_upload_cap(),
            active=any(r.get("account_id") == account_id for r in job_admission.list_active()))}
    except sqlite3.Error as exc:
        return {"error": f"db read error: {exc}", "users": []}
    finally:
        conn.close()


def _ledger_progress_fraction(account_id: int | None = None,
                              users: list[str] | None = None) -> float | None:
    """Cached: /api/job and /api/spa/activity (left uncached as a "64 ms"
    reader) both reach this on every poll, and tui.collect_snapshot is a
    full-ledger scan. Live, 1.73M audit_log rows: py-spy caught three request
    threads inside it at once while one tab held webui.py at ~80% of a core."""
    if users:
        return core._cached_payload("ledger_progress_fraction:" + ",".join(sorted(users)),
                               lambda a: core._ledger_progress_fraction_uncached(a, users),
                               account_id, stable=True)
    return core._cached_payload("ledger_progress_fraction",
                           core._ledger_progress_fraction_uncached, account_id, stable=True)


def _users_progress_fraction(snap, users: list[str]) -> float | None:
    """How far a run for these users is through their Drive and mail: items
    REACHED (copied, failed or skipped -- a Split run leaves most mail to the DMS,
    and copied-only would never reach 100%) over what discovery expected, each
    service capped at its own expectation. None when nothing was discovered."""
    want = {u.lower() for u in users}
    reached = expected = 0
    for u in snap.users:
        if u.source.lower() not in want:
            continue
        reached += min(u.drive_done + u.drive_failed + u.drive_skipped, u.exp_drive)
        reached += min(u.mail_done + u.mail_failed + u.mail_skipped, u.exp_mail)
        expected += u.exp_drive + u.exp_mail
    return reached / expected if expected > 0 else None


def _ledger_progress_fraction_uncached(account_id: int | None = None,
                                      users: list[str] | None = None) -> float | None:
    """The same items_done/items_expected fraction the header progress bar
    and snapshot_payload() already compute from the ledger -- reused here
    rather than re-derived, since tui.collect_snapshot() is the one place
    that already resolves partial per-service completion into one number."""
    import sqlite3

    from config import Settings

    conn = core._db_conn(account_id)
    if conn is None:
        return None
    try:
        import tui

        snap = tui.collect_snapshot(conn, Settings(account_id=account_id).effective_upload_cap())
        if users:
            return core._users_progress_fraction(snap, users)
        return snap.totals.get("fraction")
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _ledger_eta(key, frac: float, elapsed: float, now=None) -> int | None:
    """Seconds left for a ledger-backed run, from progress made SINCE it was first
    seen -- never from elapsed time alone. The ledger fraction includes everything
    earlier runs did, so a resumed run read "55%, ~20s left" 25 seconds in. None
    until this run has moved the fraction at all."""
    t = (now or time.time)()
    start = t - elapsed
    seen = core._LEDGER_SEEN.get(key)
    if seen is None or abs(seen[0] - start) > 60:       # first look, or a new run
        core._LEDGER_SEEN[key] = (start, t, frac)
        return None
    _, t0, f0 = seen
    if frac <= f0 or t <= t0:
        return None
    return round((1 - frac) * (t - t0) / (frac - f0))


def _job_progress(name: str, lines: list[str], elapsed: float,
                  account_id: int | None = None,
                  users: list[str] | None = None) -> tuple[int | None, int | None]:
    """(progressPct, etaSeconds) for the running job, or (None, None) when
    there is no reliable source for either -- guessing a percentage from
    nothing but log lines is worse than showing none at all.

    ETA is extrapolated linearly from elapsed time and fraction complete:
    it assumes the remaining work costs the same, per item, as the work
    already done. That is wrong the instant one user has 10x another's
    mailbox, but it is the same assumption every "time remaining" bar
    anyone has ever used makes, and it gets more accurate as fraction
    grows -- which is exactly when an operator starts actually watching it.

    account_id matters only for the ledger-backed branch below: a migrate
    for account 3 has account 3's own migration.db, and reading the legacy
    (account_id=None) one instead -- which every caller here did until this
    parameter existed -- finds a different tenant's ledger, or none at all,
    and reports no progress for a run that is plainly making some. Confirmed
    live: Progress and ETA read "--" for a real, healthy multi-hour SaaS
    migration the whole time it ran, because nothing had ever threaded the
    account through to here.
    """
    # A job that counts itself wins over every heuristic below: it is the
    # job's own statement of where it is, not an inference about it -- but
    # only about the phase it is in now, not one it finished an hour ago.
    lines = core._current_phase(lines)
    if name in ("migrate", "delta"):
        lines = [ln for ln in lines if not core._NOT_JOB_PROGRESS_RE.match(ln)]
    # A migration's own counters are its sub-steps' (groups "[2/2]", shared drives "[1/1]"),
    # never the run: live, dharan.gov.np read 100% minutes into a pass. Its progress is the
    # ledger's done over discovery's expected, below.
    pct = None if name in ("migrate", "delta") else core._counter_progress_pct(lines)
    if name == "verify" and pct is not None and pct >= 100:
        return None, None  # Counted phase complete; live job may still reconcile or recheck.
    if pct is not None:
        pass
    elif name == "seed":
        pct = core._seed_job_pct(lines)
        if pct is None:
            pct = core._seed_progress_pct(lines)
    elif name in ("migrate", "delta", "discover"):
        frac = (core._ledger_progress_fraction(account_id, users) if users
                else core._ledger_progress_fraction(account_id))
        pct = round(frac * 100) if frac is not None else None
        if frac is not None:
            return pct, core._ledger_eta((account_id, tuple(users or ())), frac, elapsed)
    # A live process can still be doing cleanup after its counted work hits
    # 100%, but there is no meaningful time-left projection at that point.
    # Returning zero produced the contradictory "100% · ETA 0s" pill while
    # the job was still running (and, for stale counters, still had work).
    if pct is None or pct <= 0 or pct >= 100 or elapsed <= 0:
        return pct, None
    eta = round(elapsed * (100 - pct) / pct)
    return pct, eta


def _job_activity_entry() -> dict | None:
    """
    A synthetic ActivityEvent for the one background job, if any.

    audit_log-backed activity is structurally blind to seed_sandbox.py,
    reset_target.py, and deploy_remote.py: none of them ever write a row
    to it (seed_sandbox.py calls Google's APIs directly; see
    webui_spa.py's module docstring on why nothing here makes a live API
    call of its own). Without this, "what is happening right now" lived in
    two places depending on which kind of work it was -- the ledger-backed
    feed for a migration, and only JobProgress's own panel for everything
    else -- and a seed run looked like nothing was happening at all here.

    Reshapes the same live Job state JobProgress already streams (see
    Job.snapshot()) into one row at the front of the list, so it is not a
    second thing to check.
    """
    snap = core.JOB.snapshot()
    if not snap["running"]:
        ext = core._external_job_snapshot()
        if ext is not None:
            snap = ext
    if not snap["name"]:
        return None
    last = next((ln for ln in reversed(snap["lines"]) if ln.strip()), "")
    if snap["running"]:
        status, action = "in_progress", f"{snap['name']} running"
    elif snap["rc"] == 0:
        status, action = "completed", f"{snap['name']} finished"
    else:
        status, action = "needs_attention", f"{snap['name']} stopped (exit {snap['rc']})"
    return {
        "id": f"job:{snap['name']}:{snap['total']}",
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "user": "System",
        "action": action,
        "status": status,
        "details": last[:200] or None,
        # See Job.snapshot()/_job_progress(): percentage can still be
        # meaningful after a job stops (its final figure), an ETA cannot.
        "progressPct": snap["progressPct"],
        "etaSeconds": snap["etaSeconds"],
    }


def spa_activity_payload(account_id: int | None = None) -> dict:
    import sqlite3

    import webui_spa

    job_entry = core._job_activity_entry()
    conn = core._db_conn(account_id)
    if conn is None:
        # Still surfaced: a job can run before init-db has ever been done
        # (a seed-only session, say), and the operator should see it -- but
        # the "no database yet" note is real diagnostic information too
        # (see ActivityFeed.tsx's error banner), so it is kept, not dropped
        # just because there also happens to be a job to show.
        return {"error": "no database yet", "activity": [job_entry] if job_entry else []}
    try:
        activity = webui_spa.activity_payload(conn)
        return {"error": "", "activity": ([job_entry] if job_entry else []) + activity}
    except sqlite3.Error as exc:
        return {"error": f"db read error: {exc}",
               "activity": [job_entry] if job_entry else []}
    finally:
        conn.close()


def spa_metrics_payload(account_id: int | None = None) -> dict:
    import sqlite3

    import tui
    import webui_spa
    from config import Settings

    settings = Settings(account_id=account_id)

    def ledger_totals(account_id):
        conn = core._db_conn(account_id)
        if conn is None:
            return {}
        try:
            return tui.collect_snapshot(conn, settings.effective_upload_cap()).totals
        except sqlite3.Error:
            return {}
        finally:
            conn.close()

    # The host figures (load, RAM, disk) stay live; only the ledger scan behind them is
    # kept while the ledger stands.
    totals = core._cached_payload("spa_metrics_totals", ledger_totals, account_id, stable=True)
    return webui_spa.metrics_payload(settings, settings.effective_upload_cap(), totals)


def spa_stages_payload(account_id: int | None = None) -> dict:
    import sqlite3

    import webui_spa
    from config import Settings

    conn = core._db_conn(account_id)
    if conn is None:
        return {"error": "no database yet", "stages": []}
    try:
        return {"error": "", "stages": webui_spa.stages_payload(
            conn, Settings(account_id=account_id), core.JOB.finished)}
    except sqlite3.Error as exc:
        return {"error": f"db read error: {exc}", "stages": []}
    finally:
        conn.close()


def spa_shared_drives_payload(account_id: int | None = None) -> dict:
    import sqlite3

    import webui_spa

    conn = core._db_conn(account_id)
    if conn is None:
        return {"error": "no database yet", "sharedDrives": {}}
    try:
        return {"error": "", "sharedDrives": webui_spa.shared_drives_payload(conn)}
    except sqlite3.Error as exc:
        return {"error": str(exc), "sharedDrives": {}}


def spa_verification_payload(account_id: int | None = None) -> dict:
    import sqlite3

    import webui_spa
    from config import Settings

    conn = core._db_conn(account_id)
    if conn is None:
        return {"error": "no database yet", "verification": []}
    try:
        return {"error": "", "verification": webui_spa.verification_payload(
            conn, Settings(account_id=account_id))}
    except sqlite3.Error as exc:
        return {"error": f"db read error: {exc}", "verification": []}
    finally:
        conn.close()


def spa_report_payload(account_id: int | None = None) -> dict:
    import sqlite3

    import webui_spa
    from config import Settings

    conn = core._db_conn(account_id)
    if conn is None:
        return {"error": "no database yet", "report": None}
    try:
        # The most recently run job's own timing, not a scan over audit_log --
        # see webui_spa.report_payload's docstring for why.
        report = webui_spa.report_payload(conn, Settings(account_id=account_id), core.JOB.started, core.JOB.finished)
        return {"error": "", "report": report}
    except sqlite3.Error as exc:
        return {"error": f"db read error: {exc}", "report": None}
    finally:
        conn.close()


def scope_payload(account_id: int | None = None) -> dict:
    """The scope matrix plus discovered volume, rendered server-side."""
    import scope as scope_mod

    conn = core._db_conn(account_id)
    volume = {}
    if conn is not None:
        try:

            class _Shim:
                conn = conn

            volume = scope_mod.planned_volume(_Shim())
        except Exception:  # noqa: BLE001
            volume = {}
        finally:
            conn.close()

    tally = scope_mod.counts()
    lines = [
        "MIGRATION SCOPE — what this engine moves",
        "",
        "  [+] FULL     high fidelity",
        "  [~] PARTIAL  migrated with a named fidelity loss",
        "  [-] NONE     not migrated by this engine",
        "",
    ]
    for svc in scope_mod.SERVICES:
        t = tally.get(svc, {})
        lines.append(f"  {svc:<10} full {t.get('FULL', 0):>2}   "
                     f"partial {t.get('PARTIAL', 0):>2}   none {t.get('NONE', 0):>2}")
    if volume.get("users"):
        lines += ["",
                  f"  Discovered volume: {volume['files']:,} files, "
                  f"{volume['folders']:,} folders, {volume['native']:,} native docs, "
                  f"{core._human_bytes(volume['bytes'])}, {volume['messages']:,} messages, "
                  f"max depth {volume['max_depth']}"]
    else:
        lines += ["", "  Discovered volume: run 'discover' to populate."]
    lines += scope_mod.as_text(width=100)
    return {"lines": lines, "totals": tally, "volume": volume}


def _human_bytes(n: int) -> str:
    n = int(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if n < 1024 or unit == "PB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return f"{n:.1f} PB"


def available_job_logs() -> list[dict]:
    """Every per-job transcript on disk, newest first.

    These are where a launched run's own stdout and stderr land -- so a
    traceback that kills a migration is in one of these files and in no
    other. Until this listed them, the only way to read one was to log in
    to the box.
    """
    here = os.path.dirname(os.path.abspath(core.__file__))
    root = os.path.join(here, "logs", "jobs")
    out: list[dict] = []
    for account in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        folder = os.path.join(root, account)
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            if not name.endswith(".log"):
                continue
            full = os.path.join(folder, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            out.append({"account": account, "job": name[: -len(".log")],
                        "bytes": st.st_size, "modified": st.st_mtime})
    out.sort(key=lambda r: r["modified"], reverse=True)
    return out


def job_pids() -> set[int]:
    """Every pid a job runs under: registered with job_admission, or one ps sees."""
    pids = {r["pid"] for r in job_admission.list_active() if r.get("pid")}
    return pids | {int(p["pid"]) for p in core._external_processes() if p.get("pid")}


def host_busy() -> list[str]:
    """What a service restart would kill -- sync_vps.sh's rule, in one place here."""
    import host_ops
    busy = [f"{r['job_name']} (account {r['account_id']}, pid {r['pid']})"
            for r in job_admission.list_active()]
    seen = {r["pid"] for r in job_admission.list_active()}
    busy += [f"{p.get('name')} (pid {p['pid']})" for p in core._external_processes()
             if int(p["pid"]) not in seen]
    return busy + host_ops.unfinished_repairs()


def deploy_status() -> dict:
    """What this server runs, every deploy sync_vps.sh recorded on it (logs/deploys.jsonl,
    newest first), and what a restarting deploy would stop right now (host_busy). The
    Deploy page knew only its own laptop-era form, and said "No deploys recorded" after
    five deploys in a day."""
    from datetime import datetime, timezone
    stamp = os.path.join(core.HERE, "DEPLOYED_COMMIT")
    try:
        with open(stamp, encoding="utf-8") as fh:
            commit = fh.read().strip()
        at = datetime.fromtimestamp(os.path.getmtime(stamp), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OSError:
        commit, at = "", None
    history = []
    try:
        with open(os.path.join(core.HERE, "logs", "deploys.jsonl"), encoding="utf-8") as fh:
            for line in fh:
                try:
                    history.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return {"commit": commit, "deployedAt": at, "history": history[::-1][:50], "busy": core.host_busy()}


def _search_log(lines: list[str], q: str, context: int = 2) -> dict:
    """Every line holding q (case-insensitive), with a little context -- what
    `grep -n -C2` over SSH answered, over the WHOLE file, not just its tail."""
    needle = q.lower()
    hits = [i for i, line in enumerate(lines) if needle in line.lower()]
    return {"q": q, "total": len(hits),
            "matches": [{"line": i + 1,
                         "before": lines[max(0, i - context):i],
                         "text": lines[i],
                         "after": lines[i + 1:i + 1 + context]}
                        for i in hits[-core.LOG_MATCH_CAP:]]}


def logs_payload(job: str = "", account: str = "", q: str = "") -> dict:
    """Tail of the engine's own log file (what main.py writes), or -- with q --
    every matching line in the whole file."""
    from config import Settings

    # A named job reads its own transcript instead of the shared engine log.
    # Resolved through job_log_path so there is exactly one place that knows
    # the layout -- a second copy of it is how two other bugs happened today.
    if job:
        acct = None
        if account and account != "_none":
            try:
                acct = int(account)
            except ValueError:
                acct = None
        path = core.job_log_path(acct, job)
    else:
        path = Settings().log_file
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return {"path": path, "lines": ["(no log file yet)"],
                "jobs": core.available_job_logs()}
    out = {"path": path, "lines": lines[-600:], "jobs": core.available_job_logs()}
    if q.strip():
        out["search"] = core._search_log(lines, q.strip())
    return out
