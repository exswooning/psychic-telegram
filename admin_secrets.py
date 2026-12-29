"""
admin_secrets.py -- the super-admin passwords the console steps need.

Some steps have no API at all: the domain-wide delegation grant and the
Chat app configuration are forms in Google's own consoles, driven by a
browser signing in as a super admin. That password is not a credential
Bitport otherwise holds, so it lives in a root-only file outside the
checkout (mode 600), read here and never passed on argv where `ps` would
show it to every process on the box.

WHY PER SIDE
    The file held one DWD_EMAIL/DWD_PASSWORD pair, and it was the TARGET
    admin's. A source-side console step therefore signed in with the target
    admin's password and sat on the sign-in form until it timed out,
    reporting "likely 2FA/captcha" -- a guess, about a password that was
    simply for a different account. The two tenants are different Google
    organisations with different administrators; one pair cannot serve both.

    DWD_PASSWORD_SOURCE / DWD_PASSWORD_TARGET are read first, and the old
    single DWD_PASSWORD remains a fallback so an existing deployment keeps
    working unchanged.
"""

from __future__ import annotations

import os

ENV_FILE = os.getenv("BITPORT_DWD_ENV", "/etc/bitport/dwd.env")


def _load(path: str | None = None) -> dict:
    """The file as a dict. A missing file is not an error -- a deployment
    that has never run a console step simply has none."""
    out: dict = {}
    try:
        with open(path or ENV_FILE, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def password_for(side: str, path: str | None = None) -> str:
    """The password for this side's admin, or "".

    Side-specific first, then the shared fallback. Returning "" rather than
    raising is deliberate: the caller's next move is to say which credential
    is missing, which is more useful than a traceback.
    """
    env = _load(path)
    key = f"DWD_PASSWORD_{side.upper()}"
    return env.get(key) or env.get("DWD_PASSWORD") or ""


def email_for(side: str, settings=None, path: str | None = None) -> str:
    """The admin address for this side.

    The tenant config is the authority -- it is per account, and the env
    file is not. DWD_EMAIL only fills in for a deployment that predates
    per-account tenants.
    """
    if settings is not None:
        configured = getattr(settings, f"{side}_admin", "") or ""
        if configured:
            return configured
    env = _load(path)
    return env.get(f"DWD_EMAIL_{side.upper()}") or env.get("DWD_EMAIL") or ""


def missing(side: str, settings=None, path: str | None = None) -> str:
    """Why a console step for this side cannot run, or "" if it can.

    Named so the caller can say which of the two is absent. Both being
    absent has a different fix from one being absent.
    """
    who = email_for(side, settings, path)
    secret = password_for(side, path)
    if not who and not secret:
        return (f"no {side} admin address or password on file "
                f"(set DWD_PASSWORD_{side.upper()} in {ENV_FILE})")
    if not who:
        return f"no {side} admin address configured for this account"
    if not secret:
        return (f"no password on file for {who} "
                f"(set DWD_PASSWORD_{side.upper()} in {ENV_FILE})")
    return ""


# -- the admin logins a tenant's automatic teardown signs in with ------------------
#
# Kept per account and side, set at setup when the operator ticks "keep this login"
# (the operator's policy, 2026-10-04: teardown runs unattended). JSON, not KEY=VALUE:
# a password may end in a space or hold any character, and _load() strips values.
# Deleted with the rest of the pair at teardown (lifecycle.py).
LOGIN_DIR = os.getenv("BITPORT_TEARDOWN_LOGINS", "/etc/bitport/teardown")


def _login_path(account_id: int, side: str) -> str:
    if side not in ("source", "target"):
        raise ValueError(f"side must be source or target, got {side!r}")
    return os.path.join(LOGIN_DIR, f"{int(account_id)}-{side}.json")


def save_teardown_login(account_id: int, side: str, email: str, password: str) -> None:
    import json
    os.makedirs(LOGIN_DIR, mode=0o700, exist_ok=True)
    fd = os.open(_login_path(account_id, side), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"email": email, "password": password}, fh)
    try:
        write_account_logins(account_id)
    except OSError:      # the import's own file is a convenience; a kept login never fails over it
        pass


# The DMS signs in with the account's own KEY=value file, read before dwd.env (lesson 8). Each client's was written by
# hand from the logins kept above (infinexcreation.com, 26 Dec 2026, lesson 118); setup writes it now.
ACCOUNT_LOGIN_DIR = os.getenv("BITPORT_ACCOUNT_LOGINS", "/etc/bitport/accounts")


def write_account_logins(account_id: int) -> str | None:
    """/etc/bitport/accounts/<id>.env (root, 600) from this account's kept logins: the target's (the DMS signs in to
    the target's console) and, when kept, the source's (its approval then needs no click). None, and nothing written,
    without a target login or with a password the KEY=value lines cannot hold exactly."""
    t_email, t_pw = teardown_login(account_id, "target")
    s_email, s_pw = teardown_login(account_id, "source")
    if not (t_email and t_pw):
        return None
    pairs = [("DWD_EMAIL", t_email), ("DWD_PASSWORD_TARGET", t_pw)]
    if s_email and s_pw:
        pairs += [("DWD_EMAIL_SOURCE", s_email), ("DWD_PASSWORD_SOURCE", s_pw)]
    path = os.path.join(ACCOUNT_LOGIN_DIR, f"{int(account_id)}.env")
    if any(v != v.strip() or "\n" in v or "\r" in v for _, v in pairs):
        # The readers strip each value, so it would sign in with another password; an older file would sign in
        # with a stale one. None: the pre-flight then names the missing login.
        try:
            os.remove(path)
        except OSError:
            pass
        return None
    os.makedirs(ACCOUNT_LOGIN_DIR, mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("# written by Bitport from the setup logins kept for teardown\n")
        fh.writelines(f"{k}={v}\n" for k, v in pairs)
    os.replace(tmp, path)
    return path


def teardown_login(account_id: int, side: str) -> tuple[str, str]:
    """(email, password) with the address that Workspace uses today, or ("", "") when none was kept or none fits any more.
    After a domain switch the address kept at setup is the OTHER Workspace's admin: the clean-up would have signed in there
    with the wrong password every day, or, had both been the same, called what it did not find removed (lesson 207)."""
    import json
    import domain_guard
    try:
        with open(_login_path(account_id, side), encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return "", ""
    email = domain_guard.address_today(d.get("email") or "", int(account_id), side)
    return (email, d.get("password") or "") if email else ("", "")


def forget_teardown_logins(account_id: int) -> None:
    for path in [_login_path(account_id, side) for side in ("source", "target")] + [
            os.path.join(ACCOUNT_LOGIN_DIR, f"{int(account_id)}.env")]:
        try:
            os.remove(path)
        except OSError:
            pass
