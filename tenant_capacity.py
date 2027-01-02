"""How big a tenant is: its user count (Directory) and its admin's Drive storage quota.

Every field fails alone: a value that could not be read is None with a reason in `errors`,
never an exception -- the caller must not mistake "could not ask" for "zero"."""
from __future__ import annotations

import datetime
import os

G = "https://www.googleapis.com/auth/"


def _service(key, admin, api, version, scopes):
    """The first of `scopes` this key mints for the admin; raises the last refusal."""
    from googleapiclient.discovery import build
    import readiness
    err: Exception | None = None
    for s in scopes:
        try:
            # Mint now: build() is lazy, so without this the first scope always "worked" and a
            # key delegated only the wider one (s.'s target: drive, not drive.readonly) read
            # as storage unknown.
            from google.auth.transport.requests import Request
            creds = readiness._creds(key, [G + s], admin)
            creds.refresh(Request())
            return build(api, version, credentials=creds, cache_discovery=False)
        except Exception as exc:      # noqa: BLE001
            err = exc
    raise err or RuntimeError("no scope")


def _users(key, domain, admin) -> int:
    svc = _service(key, admin, "admin", "directory_v1",
                   ("admin.directory.user.readonly", "admin.directory.user"))
    n, token = 0, None
    while True:
        out = svc.users().list(domain=domain, maxResults=500, pageToken=token,
                               fields="nextPageToken,users(primaryEmail)").execute()
        n += len(out.get("users", []))
        token = out.get("nextPageToken")
        if not token:
            return n


def _storage(key, admin) -> dict:
    svc = _service(key, admin, "drive", "v3", ("drive.readonly", "drive"))
    q = svc.about().get(fields="storageQuota(limit,usage)").execute().get("storageQuota", {})
    # limit absent = no limit; usage is always counted
    return {"limit": int(q["limit"]) if q.get("limit") is not None else None,
            "usage": int(q.get("usage") or 0)}


def read(settings, side: str) -> dict:
    domain = (getattr(settings, f"{side}_domain", "") or "").strip().lower()
    admin = (getattr(settings, f"{side}_admin", "") or "").strip()
    key = getattr(settings, f"{side}_sa_key", "")
    out = {"side": side, "users": None, "storage": None, "errors": {},
           "checkedAt": datetime.datetime.now(datetime.timezone.utc).isoformat()}
    if not (domain and admin and key and os.path.isfile(key)):
        out["errors"]["setup"] = f"no {side} domain, admin or key set up"
        return out
    for field, fn in (("users", lambda: _users(key, domain, admin)),
                      ("storage", lambda: _storage(key, admin))):
        try:
            out[field] = fn()
        except Exception as exc:      # noqa: BLE001 - reported per field
            out["errors"][field] = f"{type(exc).__name__}: {str(exc)[:160]}"
    return out


def refusal(target: dict, source: dict, whole_tenant: bool = True) -> str | None:
    """Why a migration cannot fit, or None -- also None whenever a number is unknown.
    The source's usage is the whole tenant's pool, so a run of a few users (a pilot)
    is held only to a known limit of 0, never to the whole pool's size."""
    t, s = target.get("storage"), source.get("storage")
    if not t or t.get("limit") is None:
        return None            # unknown, or unlimited
    if t["limit"] == 0:
        return "the target has a storage limit of 0, so it cannot store any files"
    if not (whole_tenant and s and s.get("usage") is not None):
        return None
    # A pooled tenant's limit grows by one account's share with every licensed account the
    # run creates (Business Starter: 30 GB each) -- live, s. held 32.2 GB for its one account
    # before taking dharan's 45. Projected from the target's own share per account.
    limit = t["limit"]
    tu, su = target.get("users"), source.get("users")
    if tu and su and su > tu:
        limit += t["limit"] // tu * (su - tu)
    if limit - t["usage"] < s["usage"]:
        gb = lambda b: f"{b / 1e9:.1f} GB"      # noqa: E731
        return (f"the target will have {gb(limit - t['usage'])} free once its accounts exist, "
                f"but the source uses {gb(s['usage'])}")
    return None


_SEAT_CACHE: dict = {}


def seat_holders_outside_migration(settings, directory=None, mapped=None, ttl: int = 300) -> list[str]:
    """Target accounts that hold a licence seat but are not part of this migration (not an admin, mapped to no source user): what
    to rename or remove to free one when a run stops at "Domain user limit reached". On a. -> b. (6 Dec 2026) one empty fixture
    account held the 300th seat while p120 had none, and finding it was by hand. Deleting an account holds its seat about 20
    days, so reusing (renaming) one is the quick way. Cached for `ttl` s: a run with many unseated users asks once. [] on any error --
    a diagnosis must never throw."""
    import sqlite3
    import time
    key = settings.target_domain
    hit = _SEAT_CACHE.get(key)
    if hit and time.time() - hit[0] < ttl and directory is None:
        return hit[1]
    try:
        if directory is None:
            from auth import AuthManager
            directory = AuthManager(settings).directory("target")
        if mapped is None:
            with sqlite3.connect(f"file:{settings.db_path}?mode=ro", uri=True) as c:
                mapped = {r[0].lower() for r in c.execute("SELECT target_email FROM identity_map WHERE target_email IS NOT NULL")}
        admin = (settings.target_admin or "").lower()
        out, token = [], None
        while True:
            r = directory.users().list(domain=settings.target_domain, maxResults=500, pageToken=token,
                                       fields="nextPageToken,users(primaryEmail,isAdmin)").execute()
            out += [u["primaryEmail"].lower() for u in r.get("users", []) if not u.get("isAdmin")]
            token = r.get("nextPageToken")
            if not token:
                break
        found = sorted(u for u in out if u not in mapped and u != admin)
    except Exception:      # noqa: BLE001
        return []
    _SEAT_CACHE[key] = (time.time(), found)
    return found
