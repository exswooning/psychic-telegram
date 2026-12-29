"""Admin: superadmin only, touches other accounts (moved out of api_server.py by concern, 16 Dec 2026).

Handlers only: their helpers, request models and state stay in api_server and every one of its names is reached through `core`, so a test
that monkeypatches api_server still reaches them. Imported by api_server where this section was."""
from __future__ import annotations

from datetime import datetime
import accounts_auth
import control_plane_db as cpdb
import datetime as _dt
import job_admission
import json
import os
import sqlite3

import api_server as core

app = core.app


@app.get("/api/v2/admin/accounts")
async def admin_list_accounts(op: core.Operator = core.Depends(core.operator)):
    """Every account on this install (superadmin)."""
    core.require_superadmin(op)
    return await core._off_loop(accounts_auth.list_accounts)


@app.post("/api/v2/admin/accounts")
async def admin_create_account(body: core.CreateAccount, op: core.Operator = core.Depends(core.operator)):
    """An account for a new tenant pair. The Setup Wizard always configures the
    signed-in account, so a second client's pair needs an account of its own -- and
    with sign-up closed once an install has one, nothing in the UI could make one."""
    def _create() -> tuple[bool, str]:
        try:
            aid = accounts_auth.create_account(body.email, body.password, body.name, body.plan)
        except accounts_auth.AccountError as exc:
            return False, str(exc)
        return True, f"created account {aid} ({body.email.strip().lower()})"
    return await core._gated(op, "admin.create_account", body, f"account:{body.email.strip().lower()}",
                        _create, extra_check=core.require_superadmin)


@app.get("/api/v2/gcloud/identities")
async def gcloud_identities(op: core.Operator = core.Depends(core.operator)):
    """Which gcloud sign-ins this box holds -- so a stale one is visible, not found."""
    core.require_superadmin(op)
    import gcloud_signout
    return {"identities": await core._off_loop(gcloud_signout.held)}


@app.post("/api/v2/migrations/approve")
async def approve_migration_complete(body: core.ApproveComplete, op: core.Operator = core.Depends(core.operator)):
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
        import run_watch
        gone = gcloud_signout.sign_out_all()
        st = lifecycle.approve(aid, op.name)
        run_watch.close_account(aid, f"the migration was approved as finished by {op.name}")
        drives = _copying_admin(aid, "release_copying_admin")
        # Project creation setup turned on is turned off again now -- by itself where an
        # admin login was kept; a government tenant's never is, so its card asks.
        restoring = [f'{p["name"]} on {p["domain"]}' for p in core._project_creation_owed(aid)
                     if core._restore_project_creation(aid, p["side"], "", p["setting"]) is None]
        return True, (f"migration for account {aid} approved as complete; teardown due "
                      f"{st.get('teardown_due_at') or '--'}; gcloud signed out of: "
                      + (", ".join(gone) if gone else "nothing -- no sign-in was held")
                      + (f"; turning back off: {', '.join(restoring)}"
                         if restoring else "")
                      + (f"; shared drives: {'; '.join(drives)}" if drives else ""))
    return await core._gated(op, "migration.approve_complete", body, f"account:{aid}", _approve,
                        extra_check=core.require_superadmin)


@app.post("/api/v2/project-creation/restore")
async def project_creation_restore(body: core.RestoreProjectCreation, op: core.Operator = core.Depends(core.operator)):
    """Turn a tenant's project creation back off -- setup turned it on for the migration."""
    core.require_admin(op)
    aid = core._resolve_account(body, op)

    def _go() -> tuple[bool, str]:
        why = core._restore_project_creation(aid, body.side, body.admin_password, body.setting)
        return (False, why) if why else (True, f"turning {body.setting.replace('_', ' ')} back off ({body.side})")
    return await core._gated(op, "project_creation.restore", body, body.side, _go)


@app.get("/api/v2/setup/exact-copy")
async def exact_copy_view(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """Whether this migration's government source may be copied server-side
    (config.government_exact_copy). Not a government source: not applicable."""
    core.require_reader(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)
    import config
    import domain_guard
    src = (accounts_auth.get_tenant_config(aid, "source") or {}).get("domain") or ""
    return {"government": domain_guard.is_government(src), "domain": src,
            "on": config.government_exact_copy(aid)}


@app.post("/api/v2/setup/exact-copy")
async def exact_copy_set(body: core.ExactCopy, op: core.Operator = core.Depends(core.operator)):
    """Switch exact (server-side) copies from a government source on or off. Takes effect
    on the grant only once the source is set up again: on adds `drive`, off rewrites it
    read-only (full_setup's too-wide rule)."""
    core.require_admin(op)
    aid = core._resolve_account(body, op)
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
    return await core._gated(op, "exact_copy.set", body, src, _go)


@app.get("/api/v2/lifecycle")
async def lifecycle_view(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """Where this pair is in its end of life, and exactly what its teardown will do."""
    core.require_reader(op)
    import lifecycle
    aid = account_id if (account_id and op.is_superadmin) else op.account_id

    def _read() -> dict:
        return {"accountId": aid, "state": lifecycle.state(aid) if aid else {},
                "plan": lifecycle.plan(aid) if aid else [],
                "projectCreation": core._project_creation_owed(aid),
                "teardownDays": lifecycle.TEARDOWN_DAYS}
    return await core._off_loop(_read)


def _copying_admin(aid: int, step: str) -> list[str]:
    """Approval takes the target admin off the shared drives it joined only by creating them; undo puts it back
    (shared_drives, lesson 116). A mirror still copies into them as the admin, so its pair keeps it. Never fails the
    approval or its undo: what it could not do is named in their record."""
    import mirror_scheduler
    import shared_drives
    if any(p.get("account_id") == aid for p in mirror_scheduler.enabled_pairs()):
        return ["kept the target admin: this pair's mirror copies into them as the admin"]
    try:
        return shared_drives.for_account(aid, getattr(shared_drives, step))
    except Exception as exc:      # noqa: BLE001
        return [f"not checked ({str(exc)[:120]})"]


@app.post("/api/v2/lifecycle/undo")
async def lifecycle_undo(body: core.ApproveComplete, op: core.Operator = core.Depends(core.operator)):
    """Take an approval back -- a re-run is wanted -- so no teardown is due."""
    import lifecycle
    aid = body.account_id or op.account_id

    def _undo() -> tuple[bool, str]:
        if not lifecycle.undo(aid):
            return False, "nothing to undo: not approved, or already torn down"
        drives = _copying_admin(aid, "rejoin_copying_admin")
        return True, (f"approval for account {aid} taken back; no teardown is due"
                      + (f"; shared drives: {'; '.join(drives)}" if drives else ""))
    return await core._gated(op, "migration.undo_approval", body, f"account:{aid}", _undo,
                        extra_check=core.require_superadmin)


@app.post("/api/v2/admin/accounts/{account_id}/subscription")
async def admin_set_subscription(account_id: int, body: core.SetSubscription,
                                 op: core.Operator = core.Depends(core.operator)):
    """Turn an account's subscription on or off (superadmin)."""
    def _set() -> tuple[bool, str]:
        accounts_auth.set_subscription_active(account_id, body.active)
        return True, f"subscription_active={body.active}"
    return await core._gated(op, "admin.set_subscription", body,
                        f"account:{account_id}", _set, extra_check=core.require_superadmin)


@app.post("/api/v2/admin/accounts/{account_id}/seed")
async def admin_set_seed_enabled(account_id: int, body: core.SetSeedEnabled,
                                 op: core.Operator = core.Depends(core.operator)):
    """Allow or refuse seeding for an account (superadmin)."""
    def _set() -> tuple[bool, str]:
        accounts_auth.set_seed_enabled(account_id, body.enabled)
        return True, f"seed_enabled={body.enabled}"
    return await core._gated(op, "admin.set_seed_enabled", body,
                        f"account:{account_id}", _set, extra_check=core.require_superadmin)


@app.post("/api/v2/admin/accounts/{account_id}/pair-limit")
async def admin_set_pair_limit(account_id: int, body: core.SetPairLimit,
                               op: core.Operator = core.Depends(core.operator)):
    """How many migrations a login may hold, its own included."""
    def _set() -> tuple[bool, str]:
        accounts_auth.set_pair_limit(account_id, body.limit)
        return True, f"pair_limit={body.limit}"
    return await core._gated(op, "admin.set_pair_limit", body,
                        f"account:{account_id}", _set, extra_check=core.require_superadmin)


@app.post("/api/v2/migrations")
async def open_migration(body: core.OpenMigration, op: core.Operator = core.Depends(core.operator)):
    """A new, empty migration owned by the signed-in login -- its own keys, ledger
    and jobs -- so a second pair never displaces the first. Refused at the login's
    pair_limit (superadmins: none)."""
    core.require_login(op)
    made: dict = {}

    def _open() -> tuple[bool, str]:
        try:
            made["id"] = accounts_auth.create_migration(op.login_id, body.name,
                                                        op.is_superadmin)
        except accounts_auth.AccountError as exc:
            return False, str(exc)
        return True, f"migration {made['id']} opened"
    resp = await core._gated(op, "migration.open", body, body.name or None, _open)
    return core.JSONResponse({**json.loads(resp.body), "accountId": made.get("id")},
                        status_code=resp.status_code)


@app.post("/api/v2/admin/accounts/{account_id}/delete")
async def admin_delete_account(account_id: int, body: core.DeleteAccount,
                               op: core.Operator = core.Depends(core.operator)):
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
    return await core._gated(op, "admin.delete_account", body, f"account:{account_id}",
                        _delete, extra_check=core.require_superadmin)


@app.get("/api/v2/rate-ceilings/{account_id}")
async def rate_ceilings(account_id: int, op: core.Operator = core.Depends(core.operator)):
    """The per-project rate each tenant side has proven it can take (rate_limiter_ceiling)
    -- a fresh run starts there instead of the configured guess."""
    core.require_login(op)
    core._require_account_access(account_id, op)

    def _read() -> list[dict]:
        path = core._account_db_path(account_id)
        if not path or not os.path.isfile(path):
            return []
        with cpdb.ro(path) as conn:
            try:
                return [dict(r) for r in conn.execute(
                    "SELECT tenant, ceiling, updated_at FROM rate_limiter_ceiling ORDER BY tenant")]
            except sqlite3.Error:
                return []
    return {"accountId": account_id, "ceilings": await core._off_loop(_read)}


@app.post("/api/v2/rate-ceilings/{account_id}/forget")
async def forget_rate_ceiling(account_id: int, body: core.ForgetCeiling,
                              op: core.Operator = core.Depends(core.operator)):
    """Drop a learned ceiling, so the next run discovers it again from the configured
    guess. Live, one learned from a per-user 403 (not a project limit) capped a run."""
    core._require_account_access(account_id, op)

    def _forget() -> tuple[bool, str]:
        path = core._account_db_path(account_id)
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
    return await core._gated(op, "rate_ceiling.forget", body, f"account:{account_id}", _forget)


@app.post("/api/v2/users/reopen")
async def reopen_user_services(body: core.ReopenUser, op: core.Operator = core.Depends(core.operator)):
    """main.py reopen-service for one user -- or, with no services named, the whole
    user (db.reopen_identity): the next migrate genuinely reattempts what it would
    otherwise skip as done."""
    account_id = body.account_id if body.account_id is not None else op.account_id
    core._require_account_access(account_id, op)

    def _reopen() -> tuple[bool, str]:
        busy = core._ledger_writer_running(account_id)
        if busy:
            return False, f"{', '.join(busy)} is running on this account; reopen once it ends"
        path = core._account_db_path(account_id)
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
    return await core._gated(op, "user.reopen", body, f"user:{body.source_email}", _reopen)
