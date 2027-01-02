"""SaaS accounts: signup, login, logout, whoami (moved out of api_server.py by concern, 16 Dec 2026).

Handlers only: their helpers, request models and state stay in api_server and every one of its names is reached through `core`, so a test
that monkeypatches api_server still reaches them. Imported by api_server where this section was."""
from __future__ import annotations

import accounts_auth
import logging

import api_server as core

app = core.app


@app.post("/api/v2/auth/signup")
async def auth_signup(body: core.SignupRequest, response: core.Response):
    """Create an account and sign it in (only when this install is open for signup)."""
    if not await core._off_loop(core._signup_open):
        raise core.HTTPException(
            403, "this Bitport install is not open for signup -- accounts "
                 "are created by an administrator")
    try:
        account_id = await core._off_loop(
            accounts_auth.create_account, body.email, body.password, body.name, body.plan)
    except accounts_auth.AccountError as exc:
        raise core.HTTPException(400, str(exc))
    token = await core._off_loop(accounts_auth.create_session, account_id)
    core._set_session_cookie(response, token)
    return {"ok": True, "accountId": account_id}


@app.post("/api/v2/auth/login")
async def auth_login(body: core.LoginRequest, response: core.Response):
    """Sign in with email and password and set the session cookie; one message for every failure, so emails cannot be guessed."""
    account_id = await core._off_loop(accounts_auth.authenticate, body.email, body.password)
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
            held = await core._off_loop(accounts_auth.login_locked_for, body.email)
            if held:
                core.log.warning("login refused: %s is locked for another %ss",
                            body.email, held)
        except Exception:      # noqa: BLE001 - never fail a login on logging
            logging.getLogger(core.__name__).debug("ignored an error", exc_info=True)
        raise core.HTTPException(401, "wrong email or password")
    token = await core._off_loop(accounts_auth.create_session, account_id)
    core._set_session_cookie(response, token)
    return {"ok": True, "accountId": account_id}


@app.post("/api/v2/auth/logout")
async def auth_logout(response: core.Response, bp_session: str = core.Cookie(default="")):
    """End this session and clear its cookie."""
    if bp_session:
        await core._off_loop(accounts_auth.delete_session, bp_session)
    response.delete_cookie(core.SESSION_COOKIE)
    return {"ok": True}


@app.get("/api/v2/auth/me")
async def auth_me(op: core.Operator = core.Depends(core.operator)):
    """Who is signed in: the account, its plan and flags, and the migration this request is about."""
    if op.login_id is None:
        raise core.HTTPException(401, "not signed in")
    account = await core._off_loop(accounts_auth.get_account, op.login_id)
    if account is None:  # session outlived the account row somehow
        raise core.HTTPException(401, "not signed in")
    return {"id": account["id"], "email": account["email"],
            "name": account["name"], "plan": account["plan"],
            "created_at": account["created_at"],
            "subscription_active": bool(account["subscription_active"]),
            "is_superadmin": bool(account["is_superadmin"]),
            "seed_enabled": bool(account["seed_enabled"]),
            # The migration this request was about (the switcher's choice, or the login's own).
            "migration_id": op.account_id}
