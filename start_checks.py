"""Before Start: what a run needs that is not the tenants' data, asked at once and refused with the reason.

A run started on a box with a full disk, no route to Google, an upgrade in flight, a DMS login that
belongs to another pair or a tenant Google no longer serves fails minutes or hours in, and a restart
after the fix has already lost its ordered passes. `refusal(check(...))` answers before anything starts.
(The tenants' storage is `tenant_capacity`, asked by the same endpoint.)

Each check returns {"name", "ok", "detail"}: True passes, False is a definite refusal, None could not be
checked -- logged, never a refusal, never a pass in the detail. No secret is read into a row: the DMS
login is judged by which names the file holds and whose domain they carry, never by a value.
"""
from __future__ import annotations

import logging
import os
import socket

log = logging.getLogger(__name__)

DWD_ENV = os.getenv("BITPORT_DWD_ENV", "/etc/bitport/dwd.env")
DISK_REFUSE_PCT = int(os.getenv("PREFLIGHT_DISK_PCT", "90"))     # housekeeping opens its incident at 90
GOOGLE_HOST = ("oauth2.googleapis.com", 443)


def _row(name: str, ok, detail: str) -> dict:
    return {"name": name, "ok": ok, "detail": detail}


def check_network(connect=socket.create_connection) -> dict:
    try:
        connect(GOOGLE_HOST, timeout=8).close()
        return _row("network", True, f"{GOOGLE_HOST[0]} answers")
    except OSError as exc:
        return _row("network", False, f"cannot reach {GOOGLE_HOST[0]}: {exc}")


def check_disk(path: str, disk=None) -> dict:
    try:
        if disk is None:
            import housekeeping
            disk = housekeeping.disk
        d = disk(path if path and os.path.isdir(path) else "/")
    except Exception as exc:      # noqa: BLE001 - unknown, not a refusal
        return _row("disk", None, f"could not read the disk: {exc}")
    free_gb = d["free"] / 1e9
    if d["pct"] >= DISK_REFUSE_PCT:
        return _row("disk", False, f"the disk is {d['pct']}% full ({free_gb:.0f} GB free); "
                                   f"download-and-upload stages files on it")
    return _row("disk", True, f"{d['pct']}% used, {free_gb:.0f} GB free")


def check_upgrade(exists=os.path.exists, running=None) -> dict:
    """An unattended upgrade restarts services or wants a reboot; either kills a run's children."""
    if exists("/var/run/reboot-required"):
        return _row("upgrade", False, "a reboot is pending after an upgrade; reboot before starting")
    if running is None:
        def running():
            import subprocess
            # The upgrade itself, not unattended-upgrade-shutdown: that helper runs for the life of the box and
            # its name truncates to "unattended-upgr", so `pgrep -x unattended-upgr` always matched it (17 Nov).
            return subprocess.run(["pgrep", "-f", r"/usr/bin/unattended-upgrade( |$)"], capture_output=True).returncode == 0
    try:
        if running():
            return _row("upgrade", False, "an unattended upgrade is running; start when it has finished")
    except Exception as exc:      # noqa: BLE001
        return _row("upgrade", None, f"could not look for a running upgrade: {exc}")
    return _row("upgrade", True, "no upgrade pending or running")


def _domain(address: str) -> str:
    return (address or "").rsplit("@", 1)[-1].strip().lower()


def check_dms_login(source_domain: str, target_domain: str, path: str | None = None, account_id=None) -> dict:
    """The DMS signs in to the target's Admin console (and approves as the source admin) with the logins in
    one root-only file that serves ONE pair; webui._dms_env ignores the whole file when a login names
    another domain, so the DMS would start and find no password. The account's own file
    (/etc/bitport/accounts/<id>.env, lesson 8) is the one the DMS reads first, so it is the one judged."""
    if path is None and account_id is not None:
        own = os.path.join(os.getenv("BITPORT_ACCOUNT_LOGINS", "/etc/bitport/accounts"), f"{account_id}.env")
        path = own if os.path.exists(own) else None
    path = path or DWD_ENV
    stored: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    stored[k.strip()] = v.strip()
    except FileNotFoundError:
        return _row("dms login", False, f"{path} does not exist: the DMS cannot sign in to the target's Admin console")
    except OSError as exc:
        return _row("dms login", None, f"could not read {path}: {exc}")
    other = [f"{k} names {_domain(stored[k])}" for k, want in (("DWD_EMAIL_SOURCE", source_domain), ("DWD_EMAIL", target_domain))
             if stored.get(k) and _domain(stored[k]) != (want or "").lower()]
    if other:
        return _row("dms login", False, f"{path} holds the logins of another pair ({'; '.join(other)}), "
                                        f"not {source_domain} to {target_domain}")
    if not (stored.get("DWD_PASSWORD_TARGET") or stored.get("DWD_PASSWORD")):
        return _row("dms login", False, f"{path} has no target admin password for {target_domain}")
    if not (stored.get("DWD_EMAIL_SOURCE") and stored.get("DWD_PASSWORD_SOURCE")):
        return _row("dms login", True, "the target admin can sign in; the source admin's approval waits for a click")
    return _row("dms login", True, "both admins' logins are on file, so the approval needs no click")


def check_user_map(settings) -> dict:
    """Lesson 113: infinexcreation.com's first run (26 Dec 2026) started with nobody in the user map, moved one
    shared drive, found "no users to process" in every pass and ended rc=0, UNVERIFIED. Nobody mapped refuses."""
    import sqlite3
    path = getattr(settings, "db_path", "") or ""
    try:
        n = 0
        if os.path.isfile(path):
            with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as c:
                n = c.execute("SELECT COUNT(*) FROM identity_map WHERE entity_type='user'").fetchone()[0]
    except sqlite3.Error as exc:
        return _row("user map", None, f"could not read the user map: {exc}")
    if not n:
        return _row("user map", False, "nobody is mapped yet: build the user map first (User map page, Auto-map)")
    return _row("user map", True, f"{n} people mapped")


def check_shared_target(settings, accounts=None, ledger_of=None) -> dict:
    """Lesson 69: a second account migrating into people another account already filled overwrote that account's
    calendar copies (Google's import replaces an event with the same iCalUID). Refused, naming who overlaps, unless
    the operator says the overlap is meant (BITPORT_ALLOW_SHARED_TARGET=1, e.g. in /etc/bitport/tuning.env)."""
    import sqlite3
    me, domain = getattr(settings, "account_id", None), (getattr(settings, "target_domain", "") or "").lower()
    if me is None or not domain:
        return _row("shared target", None, "no account or target domain to compare")
    try:
        if accounts is None:
            import accounts_auth
            accounts = [a["id"] if isinstance(a, dict) else a for a in accounts_auth.list_accounts()]
        if ledger_of is None:
            from config import Settings
            ledger_of = lambda aid: Settings(account_id=aid).db_path      # noqa: E731

        def targets(aid):
            path = ledger_of(aid)
            if not path or not os.path.isfile(path):
                return set()
            with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as c:
                return {r[0].lower() for r in c.execute(
                    "SELECT target_email FROM identity_map WHERE entity_type='user' AND target_email LIKE ?",
                    (f"%@{domain}",))}
        mine = targets(me)
        clash = {aid: mine & targets(aid) for aid in accounts if aid != me}
        clash = {aid: people for aid, people in clash.items() if people}
    except Exception as exc:      # noqa: BLE001 - cannot tell: logged, never a refusal
        return _row("shared target", None, f"could not compare with other accounts: {exc}")
    if not clash:
        return _row("shared target", True, f"no other account maps into these {domain} people")
    said = "; ".join(f"account {aid}: {', '.join(sorted(p)[:5])}" + (f" and {len(p) - 5} more" if len(p) > 5 else "")
                     for aid, p in sorted(clash.items()))
    if os.getenv("BITPORT_ALLOW_SHARED_TARGET") == "1":
        return _row("shared target", True, f"allowed by BITPORT_ALLOW_SHARED_TARGET: {said}")
    return _row("shared target", False, f"another account already migrates into these people ({said}); its calendar "
                                        "copies would be overwritten. Set BITPORT_ALLOW_SHARED_TARGET=1 if that is meant")


def check_ready(settings) -> list[dict]:
    """Both tenants, as readiness asks Google (delegation, one real read per service, ownership of the ledger)."""
    import readiness
    rows = []
    for side in ("source", "target"):
        try:
            out = readiness.check(settings, side, "migrate", gate=True)
        except Exception as exc:      # noqa: BLE001
            rows.append(_row(f"{side} ready", None, f"could not ask Google: {exc}"))
            continue
        bad = [f"{c['name']}: {c['detail']}" for c in out["checks"] if c["ok"] is False]
        unknown = [c["name"] for c in out["checks"] if c["ok"] is None]
        rows.append(_row(f"{side} ready", False if bad else (None if unknown else True),
                         "; ".join(bad[:4]) if bad else
                         (f"could not check {', '.join(unknown)}" if unknown else f"{out['domain']} is ready")))
    return rows


def check(settings, *, needs_dms: bool = False, ready=check_ready) -> list[dict]:
    if os.environ.get("BITPORT_PREFLIGHT", "1") == "0":      # the test suite: no network, no box
        return []
    rows = [check_network(), check_disk(getattr(settings, "scratch_dir", "")), check_upgrade()]
    if needs_dms:
        rows.append(check_dms_login(getattr(settings, "source_domain", ""), getattr(settings, "target_domain", ""),
                                    account_id=getattr(settings, "account_id", None)))
    rows.append(check_user_map(settings))
    rows.append(check_shared_target(settings))
    # Readiness needs the network; with none it only repeats the same cause.
    if rows[0]["ok"] is not False:
        rows += ready(settings)
    return rows


def refusal(rows: list[dict]) -> str | None:
    bad = [f"{r['name']}: {r['detail']}" for r in rows if r["ok"] is False]
    for r in rows:
        if r["ok"] is None:
            log.warning("preflight: %s could not be checked (%s); starting anyway", r["name"], r["detail"])
    return "; ".join(bad) if bad else None
