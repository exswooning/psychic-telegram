"""Deploy history (moved out of webui.py by concern, 16 Dec 2026).

Functions only: classes and state stay in webui and every one of its names is reached through `core`, so a test
that monkeypatches webui still reaches them. Imported by webui where this section was."""
from __future__ import annotations

import json
import logging
import os
import time

import webui as core


def load_deploy_history() -> list[dict]:
    """Most recent first. Never raises -- a corrupt or absent history file
    means an empty list, not a broken Deploy tab."""
    try:
        with open(core.DEPLOY_HISTORY_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _save_deploy_history(records: list[dict]) -> None:
    tmp = core.DEPLOY_HISTORY_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(records, fh, indent=2)
    os.replace(tmp, core.DEPLOY_HISTORY_PATH)  # atomic on the same filesystem


def record_deploy_start(host: str, user: str, port: str, ui_port: str,
                        include_credentials: bool, commit: str) -> str:
    """Appends a new in-progress record and returns its id, used later to
    find and update it once the job finishes."""
    with core._DEPLOY_HISTORY_LOCK:
        records = core.load_deploy_history()
        rec_id = f"{time.time():.6f}"
        records.insert(0, {
            "id": rec_id,
            "startedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "finishedAt": None,
            "host": host, "user": user, "port": port, "uiPort": ui_port,
            "includeCredentials": include_credentials,
            "commit": commit,
            "rc": None,
        })
        del records[core._MAX_DEPLOY_HISTORY:]
        core._save_deploy_history(records)
        return rec_id


def record_deploy_finish(rec_id: str, rc: int | None) -> None:
    with core._DEPLOY_HISTORY_LOCK:
        records = core.load_deploy_history()
        for r in records:
            if r.get("id") == rec_id:
                r["rc"] = rc
                r["finishedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                break
        else:
            return  # record vanished (history trimmed mid-run) -- nothing to update
        core._save_deploy_history(records)


def _primary_ip() -> str:
    """
    This machine's outbound-facing IP, without sending any traffic --
    connect() on a UDP socket only picks a local interface/route, no packet
    actually goes anywhere. Loopback fallback keeps this from ever raising.
    """
    import socket

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return "127.0.0.1"


def read_config(account_id: int | None = None) -> dict:
    """The tenant pair on screen -- this account's, not the box's.

    This read env.sh unconditionally, so a signed-in SaaS account saw the
    placeholder tenants the box happens to carry. Confirmed live: the header
    read "Source: c.example.com" for an account whose real source tenant is
    source.rohitrokaya.com.np with 200 users. It is the same fault
    _account_env() already fixes for the action buttons -- a signed-in
    tenant being shown, and acting on, another set of domains entirely --
    reappearing on the one line of chrome that is visible from every page.

    env.sh stays the fallback: a single-tenant box (and every install before
    accounts existed) has no tenant_configs row and is correctly described
    by it.
    """
    from wizard import load_env

    env = load_env(core.ENV_PATH)
    out = {field: env.get(key, "") for field, key, _, _ in core._CONFIG_FIELDS}
    if account_id is None:
        return out
    try:
        from config import Settings

        st = Settings(account_id=account_id)
        for field, attr in (("source_domain", "source_domain"),
                            ("target_domain", "target_domain"),
                            ("source_admin", "source_admin"),
                            ("target_admin", "target_admin")):
            val = (getattr(st, attr, "") or "").strip()
            if val:
                out[field] = val
    except Exception:      # noqa: BLE001 - the header must never 500 a page
        logging.getLogger(core.__name__).debug("ignored an error", exc_info=True)
    return out


def validate_config(body: dict) -> tuple[dict, str]:
    """Returns (clean, error). Empty error means every field is acceptable."""
    clean = {}
    for field, key, pattern, hint in core._CONFIG_FIELDS:
        val = (body.get(field) or "").strip().lower()
        if not val:
            return {}, f"{field.replace('_', ' ')} is required — {hint}"
        if not pattern.match(val):
            return {}, f"{val!r} is not {hint}"
        clean[key] = val
    # An admin outside the domain it administers is the single most common
    # entry error here, and it fails much later with a confusing 401.
    for admin_key, domain_key, side in (("SOURCE_ADMIN", "SOURCE_DOMAIN", "source"),
                                        ("TARGET_ADMIN", "TARGET_DOMAIN", "target")):
        if not clean[admin_key].endswith("@" + clean[domain_key]):
            return {}, (f"{clean[admin_key]} is not in {clean[domain_key]} — the "
                        f"{side} admin must be an account in the {side} domain")
    if clean["SOURCE_DOMAIN"] == clean["TARGET_DOMAIN"]:
        return {}, "source and target domains must differ"
    return clean, ""


def read_deploy_config() -> dict:
    """
    The VPS connection details Deploy last used, if any.

    Previously these lived only in the browser's in-memory JS state (`dep`)
    -- gone on every page reload, and never available at all from the SPA,
    which had no deploy UI. Persisted the same way source/target domain
    config already is: KEY=VALUE pairs in env.sh, so "add my VPS once" and
    "the UI already knows it next time" are the same file.
    """
    from wizard import load_env

    env = load_env(core.ENV_PATH)
    return {
        "host": env.get("DEPLOY_HOST", ""),
        "user": env.get("DEPLOY_USER", "root"),
        "port": env.get("DEPLOY_PORT", "22"),
        "key": env.get("DEPLOY_KEY", ""),
        "ui_port": env.get("DEPLOY_UI_PORT", "8080"),
    }


def validate_deploy_config(body: dict) -> tuple[dict, str]:
    """
    Returns (env-var pairs to persist, error). Empty error means acceptable.

    Reuses deploy_remote.validate() rather than re-deriving the host/user
    patterns here -- the same check /api/deploy itself relies on before
    ever shelling out to rsync/ssh.
    """
    import deploy_remote

    host = (body.get("host") or "").strip()
    user = (body.get("user") or "root").strip()
    key = (body.get("key") or "").strip()
    try:
        port = int(body.get("port") or 22)
        ui_port = int(body.get("ui_port") or 8080)
    except (TypeError, ValueError):
        return {}, "port must be a number"
    err = deploy_remote.validate(host, user, port, key)
    if err:
        return {}, err
    return {"DEPLOY_HOST": host, "DEPLOY_USER": user, "DEPLOY_PORT": str(port),
            "DEPLOY_KEY": key, "DEPLOY_UI_PORT": str(ui_port)}, ""


def write_config_raw(pairs: dict) -> None:
    """Merge arbitrary KEY=VALUE pairs into env.sh and the live environment."""
    from wizard import load_env

    env = load_env(core.ENV_PATH)
    env.update(pairs)
    lines = [f"export {k}={v}" for k, v in sorted(env.items())]
    with open(core.ENV_PATH, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    for k, v in pairs.items():
        os.environ[k] = v


def write_config(clean: dict) -> None:
    """Merge into env.sh, preserving anything setup.sh wrote (SA emails, key
    paths, tunables) so saving the form never silently discards them."""
    from wizard import load_env

    env = load_env(core.ENV_PATH)
    env.update(clean)
    env.setdefault("MIGRATION_DB", os.path.join(os.path.dirname(core.ENV_PATH), "migration.db"))
    env.setdefault("SCRATCH_DIR", os.path.join(os.path.dirname(core.ENV_PATH), "scratch"))
    lines = [f"export {k}={v}" for k, v in sorted(env.items())]
    with open(core.ENV_PATH, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    # So the running process picks the values up without a restart.
    for k, v in clean.items():
        os.environ[k] = v
    core._invalidate_all()
