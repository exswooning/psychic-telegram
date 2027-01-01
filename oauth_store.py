"""
oauth_store.py
==============
OAuth credentials for a whole tenant, obtained by an admin clicking "Allow"
instead of by anyone creating a service account.

Why this exists alongside the service-account path
--------------------------------------------------
Domain-wide delegation is the right shape for a back-office tool run by
someone comfortable in the Cloud console. It is the wrong shape for a product:
it needs a GCP project, a service account, a downloaded JSON key (which Google
now blocks by default on new organisations), and a comma-separated scope
string pasted into the Admin Console -- none of which has an API, and several
of which need roles a normal admin does not have.

OAuth moves all of that into one consent screen. An administrator signs in,
reads what is being requested, and approves it for their domain. That is a
step a non-technical person can genuinely complete.

What it costs
-------------
* Drive and Gmail scopes are *restricted*. Using them against domains other
  than your own requires Google app verification plus an annual CASA security
  assessment. Until then the consent screen shows an unverified-app warning
  and is capped at 100 users. An app marked **Internal** to a single
  organisation is exempt from all of it -- which is what makes this testable
  today.
* A refresh token is long-lived and grants exactly the scopes consented to.
  It is stored here mode 0600. Treat the token file the way you would have
  treated the JSON key.

Token layout: one file per tenant, so revoking one side does not disturb the
other.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import stat
from typing import Optional


class TokenStore:
    """Reads and writes the per-tenant OAuth token files."""

    def __init__(self, directory: str = "./oauth"):
        self.dir = directory

    def _path(self, tenant: str) -> str:
        return os.path.join(self.dir, f"{tenant}-token.json")

    def exists(self, tenant: str) -> bool:
        p = self._path(tenant)
        return os.path.exists(p) and os.path.getsize(p) > 0

    def load(self, tenant: str) -> Optional[dict]:
        if not self.exists(tenant):
            return None
        with open(self._path(tenant), encoding="utf-8") as fh:
            return json.load(fh)

    def save(self, tenant: str, data: dict) -> None:
        os.makedirs(self.dir, exist_ok=True)
        os.chmod(self.dir, stat.S_IRWXU)          # 0700
        path = self._path(tenant)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)   # 0600

    def clear(self, tenant: str) -> None:
        """Forget a tenant's token locally. Note this does NOT revoke it at
        Google -- that is done from the domain's admin console, and saying so
        matters because 'disconnected' should not imply 'access removed'."""
        if os.path.exists(self._path(tenant)):
            os.remove(self._path(tenant))

    def describe(self, tenant: str) -> dict:
        data = self.load(tenant)
        if not data:
            return {"connected": False}
        return {
            "connected": True,
            "account": data.get("account", ""),
            "domain": data.get("domain", ""),
            "scopes": data.get("scopes", []),
            "obtained": data.get("obtained", ""),
        }


def build_flow(client_config: dict, scopes: list[str], redirect_uri: str):
    """
    An installed-app OAuth flow.

    `access_type=offline` plus `prompt=consent` is what returns a refresh
    token; without both, a second authorisation of the same account silently
    yields no refresh token and the migration dies hours later when the first
    access token expires.
    """
    from google_auth_oauthlib.flow import Flow

    flow = Flow.from_client_config(client_config, scopes=scopes)
    flow.redirect_uri = redirect_uri
    return flow


def authorization_url(flow, login_hint: str = "") -> str:
    kwargs = {
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
    }
    if login_hint:
        # Nudges Google to preselect the right admin account, which matters a
        # lot when someone is signed into several.
        kwargs["login_hint"] = login_hint
    url, _state = flow.authorization_url(**kwargs)
    return url


def credentials_to_dict(creds, account: str = "", domain: str = "") -> dict:
    from datetime import datetime, timezone

    return {
        "token": creds.token,
        "refresh_token": creds.refresh_token,
        "token_uri": creds.token_uri,
        "client_id": creds.client_id,
        "client_secret": creds.client_secret,
        "scopes": list(creds.scopes or []),
        "account": account,
        "domain": domain,
        "obtained": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def credentials_from_dict(data: dict):
    from google.oauth2.credentials import Credentials

    return Credentials(
        token=data.get("token"),
        refresh_token=data.get("refresh_token"),
        token_uri=data.get("token_uri", "https://oauth2.googleapis.com/token"),
        client_id=data.get("client_id"),
        client_secret=data.get("client_secret"),
        scopes=data.get("scopes"),
    )


# -- one token per user (SOURCE_AUTH=user: no source admin) ---------------------------------------------------
# Each user's own grant, one file per address under the account's key directory, mode 0600 in a 0700 directory. One that
# Google no longer accepts is set aside under another ending (user_signin.tried): whoever it belongs to cannot be read, as if
# they had never signed in, and it is kept because an app blocked by mistake works again with the same one.
REFUSED = ".refused"


def _user_path(directory: str, email: str, ending: str = ".json") -> str:
    email = email.strip().lower()
    if not email or "/" in email or email.startswith("."):
        raise ValueError(f"not an address: {email!r}")
    return os.path.join(directory, email + ending)


def save_user(directory: str, email: str, data: dict) -> None:
    os.makedirs(directory, exist_ok=True)
    os.chmod(directory, stat.S_IRWXU)
    new = _user_path(directory, email, ".new")      # whole or not at all: a run can read it at this moment
    fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(new, _user_path(directory, email))
    with contextlib.suppress(FileNotFoundError):
        os.remove(_user_path(directory, email, REFUSED))


def load_user(directory: str, email: str, ending: str = ".json") -> Optional[dict]:
    path = _user_path(directory, email, ending)
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def rename_user(directory: str, was: str, now: str) -> None:
    """The account behind a sign-in is called something else now: the sign-in goes by that name, working or set aside."""
    for ending in (".json", REFUSED):
        data = load_user(directory, was, ending)
        if data:
            save_user(directory, now, {**data, "account": now, "domain": now.rpartition("@")[2]})
            if ending == REFUSED:
                set_aside(directory, now, True)
            os.remove(_user_path(directory, was, ending))


def set_aside(directory: str, email: str, refused: bool) -> None:
    """Google no longer accepts this sign-in, or does again."""
    ends = (".json", REFUSED) if refused else (REFUSED, ".json")
    with contextlib.suppress(FileNotFoundError):      # signed in again meanwhile
        os.replace(*(_user_path(directory, email, end) for end in ends))


def forget_users(directory: str, revoke=None) -> list[str]:
    """Take back every person's sign-in: revoked at Google, then deleted here. A revoke that fails still deletes --
    without the file this server cannot use the grant. Returns the addresses."""
    if revoke is None:
        import urllib.parse
        import urllib.request

        def revoke(token: str) -> None:
            urllib.request.urlopen(urllib.request.Request(
                "https://oauth2.googleapis.com/revoke", urllib.parse.urlencode({"token": token}).encode()), timeout=30).close()
    gone = set()
    for ending in (".json", REFUSED, ".new"):
        for who in signed_in(directory, ending):
            try:
                token = (load_user(directory, who, ending) or {}).get("refresh_token")
                if token:
                    revoke(token)
            except Exception:      # noqa: BLE001 - already withdrawn, or Google unreachable
                logging.getLogger(__name__).info("could not revoke the sign-in of %s at Google", who, exc_info=True)
            os.remove(_user_path(directory, who, ending))
            gone.add(who)
    return sorted(gone)


def signed_in(directory: str, ending: str = ".json") -> list[str]:
    """Every user who has signed in, by address; with REFUSED, those whose sign-in Google no longer accepts."""
    if not os.path.isdir(directory):
        return []
    return sorted(n[:-len(ending)] for n in os.listdir(directory) if n.endswith(ending))
