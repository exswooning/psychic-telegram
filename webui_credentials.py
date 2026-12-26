"""Credential upload (moved out of webui.py by concern, 16 Dec 2026).

Functions only: classes and state stay in webui and every one of its names is reached through `core`, so a test
that monkeypatches webui still reaches them. Imported by webui where this section was."""
from __future__ import annotations

import json
import os
import time

import webui as core


def _check_oauth_client(data: dict) -> str:
    root = data.get("installed") or data.get("web")
    if not root:
        if data.get("type") == "service_account":
            return ("that is a service-account key, not an OAuth client. The "
                    "OAuth client JSON has an \"installed\" or \"web\" section "
                    "and comes from APIs & Services -> Credentials -> Create "
                    "credentials -> OAuth client ID.")
        return ('not an OAuth client file — expected an "installed" or "web" key')
    for field in ("client_id", "client_secret", "auth_uri", "token_uri"):
        if not root.get(field):
            return f"OAuth client JSON is missing {field}"
    return ""


def _check_sa_key(data: dict) -> str:
    if data.get("type") != "service_account":
        if data.get("installed") or data.get("web"):
            return ("that is an OAuth client file, not a service-account key. "
                    "The key comes from IAM & Admin -> Service Accounts -> "
                    "Keys -> Add key -> Create new key -> JSON.")
        return 'not a service-account key — expected "type": "service_account"'
    for field in ("client_email", "private_key", "client_id", "project_id"):
        if not data.get(field):
            return f"service-account key is missing {field}"
    if "PRIVATE KEY" not in data.get("private_key", ""):
        return "the private_key field does not contain a PEM private key"
    return ""


def upload_credential(kind: str, content: str) -> dict:
    """Validate an uploaded credential file and store it mode 0600."""
    import stat as _stat

    from config import Settings

    spec = core.UPLOADS.get(kind)
    if not spec:
        return {"ok": False, "error": f"unknown upload kind {kind!r}"}
    if not content or not content.strip():
        return {"ok": False, "error": "the file is empty"}
    if len(content) > core.MAX_UPLOAD:
        return {"ok": False, "error": "that file is far too large to be a credential"}
    try:
        data = json.loads(content)
    except json.JSONDecodeError as exc:
        return {"ok": False, "error": f"not valid JSON ({exc.msg} at line {exc.lineno})"}
    if not isinstance(data, dict):
        return {"ok": False, "error": "expected a JSON object"}

    # Uploading the wrong one of these two files is easy and the resulting
    # runtime error is unrecognisable, so name the mistake here instead.
    err = spec["check"](data)
    if err:
        return {"ok": False, "error": err}

    path = spec["path"](Settings())
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    os.chmod(parent, _stat.S_IRWXU)                     # 0700

    # Keep the previous credential before replacing it. Uploading into the
    # wrong slot is a one-click mistake and the file being replaced may be the
    # only copy on this machine; a stamped backup makes that recoverable
    # instead of final. (Learned the hard way -- an overwrite during testing
    # destroyed the only copy of a real key.)
    backup = ""
    if os.path.exists(path) and os.path.getsize(path) > 0:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = f"{path}.{stamp}.bak"
        try:
            with open(path, "rb") as src, open(backup, "wb") as dst:
                dst.write(src.read())
            os.chmod(backup, _stat.S_IRUSR | _stat.S_IWUSR)
        except OSError:
            backup = ""

    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.chmod(path, _stat.S_IRUSR | _stat.S_IWUSR)       # 0600

    detail = ""
    if kind == "oauth_client":
        root = data.get("installed") or data.get("web")
        detail = root.get("client_id", "")[:32]
    else:
        detail = data.get("client_email", "")
    core._invalidate_all()
    msg = f"saved {spec['label']} to {path} (mode 0600)"
    if backup:
        msg += f"; previous file kept as {os.path.basename(backup)}"
    return {"ok": True, "path": path, "detail": detail,
            "backup": backup, "msg": msg}


def set_run_mode(mode: str) -> dict:
    """Switch what this run is for; persisted the same way as AUTH_MODE."""
    from wizard import RUN_MODES

    if mode not in RUN_MODES:
        return {"ok": False, "error": f"unknown run mode {mode!r}"}
    core.write_config_raw({"RUN_MODE": mode})
    core._invalidate_all()
    return {"ok": True, "run_mode": mode,
            "msg": f"this run is now: {RUN_MODES[mode]['label']}"}


def set_auth_mode(mode: str) -> dict:
    """
    Switch credential mode and persist it.

    Written to env.sh *and* os.environ: Settings reads AUTH_MODE at
    construction, and every request builds a fresh Settings, so the change
    takes effect on the next poll rather than needing a restart.
    """
    if mode not in core.AUTH_MODES:
        return {"ok": False, "error": f"unknown auth mode {mode!r}"}
    core.write_config_raw({"AUTH_MODE": mode})
    core._invalidate_all()
    return {"ok": True, "auth_mode": mode,
            "msg": f"credential mode set to {core.AUTH_MODES[mode]['label']}"}


def inspect_credential(kind: str) -> dict:
    """
    What is actually in the file on disk.

    "Present" is not the same as "usable". A file can arrive by scp, rsync or
    setup.sh without ever passing through the upload validator, and the two
    credential JSONs are easy to confuse. This re-reads and re-checks whatever
    is there now, and surfaces the fields that matter -- in particular the
    numeric **Client ID**, which is what step 5 needs pasted into the Admin
    Console and which is otherwise buried in the file.
    """
    from config import Settings

    spec = core.UPLOADS.get(kind)
    if not spec:
        return {"present": False, "valid": False, "error": f"unknown kind {kind!r}"}

    path = spec["path"](Settings())
    info = {"path": path, "present": False, "valid": False, "error": "", "detail": {}}
    if not (os.path.exists(path) and os.path.getsize(path) > 0):
        return info
    info["present"] = True

    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        info["error"] = f"unreadable: {exc}"
        return info
    if not isinstance(data, dict):
        info["error"] = "expected a JSON object"
        return info

    err = spec["check"](data)
    if err:
        info["error"] = err
        return info

    info["valid"] = True
    if kind == "oauth_client":
        root = data.get("installed") or data.get("web")
        info["detail"] = {
            "client_id": root.get("client_id", ""),
            "type": "installed" if data.get("installed") else "web",
            "project_id": root.get("project_id", ""),
        }
    else:
        info["detail"] = {
            "client_email": data.get("client_email", ""),
            # The 21-digit uniqueId, NOT the email -- this is the string the
            # Admin Console's domain-wide delegation screen asks for.
            "client_id": data.get("client_id", ""),
            "project_id": data.get("project_id", ""),
        }
    return info


def uploads_status() -> dict:
    out = {kind: core.inspect_credential(kind) for kind in core.UPLOADS}

    # One service account in both slots is *allowed*, not broken: delegation is
    # authorised per domain, so the same Client ID can be granted the source
    # scopes in one Admin Console and the target scopes in the other. Say what
    # it implies rather than calling it an error -- but do flag it, because it
    # is also exactly what an accidental upload into the wrong slot looks like.
    src, tgt = out.get("source_key", {}), out.get("target_key", {})
    if src.get("valid") and tgt.get("valid"):
        a = (src.get("detail") or {}).get("client_email", "")
        b = (tgt.get("detail") or {}).get("client_email", "")
        if a and a == b:
            for side in (src, tgt):
                side["warning"] = (
                    f"Both slots hold the same service account ({a}). That works "
                    f"if you authorise this one Client ID in BOTH Admin Consoles, "
                    f"each with its own scope line — but it means a single "
                    f"credential can read the source and write the target. If you "
                    f"meant to use a separate account per tenant, one of these is "
                    f"in the wrong slot."
                )
    return out


def live_check(kind: str) -> dict:
    """
    Does this credential actually work?

    Structural validity says the file is well formed; it says nothing about
    whether Google will accept it. This mints a real token and makes one API
    call as the tenant's admin, which is the only thing that distinguishes
    "valid JSON" from "delegation is granted and the account is reachable".

    Deliberately on demand: it takes seconds and must never run on a poll.
    """
    if kind == "oauth_client":
        return {"ok": False,
                "error": "an OAuth client cannot be tested without a sign-in — "
                         "use 'Connect tenant' below, which is the real test"}

    info = core.inspect_credential(kind)
    if not info["present"]:
        return {"ok": False, "error": "no file uploaded yet"}
    if not info["valid"]:
        return {"ok": False, "error": info["error"]}

    tenant = "source" if kind == "source_key" else "target"

    from config import Settings

    st = Settings()
    admin = st.source_admin if tenant == "source" else st.target_admin
    if not admin:
        return {"ok": False,
                "error": f"set the {tenant} admin address in step 2 first — a "
                         f"delegated call has to be made as a real user"}
    try:
        from auth import AuthManager

        ok, msg = AuthManager(st).verify_delegation(tenant, admin)
    except (ImportError, AttributeError) as exc:
        # Not a credential problem. Seen live as "module
        # 'googleapiclient.discovery_cache' has no attribute 'get_static_doc'"
        # after a virtualenv under /tmp was partially deleted by the OS's
        # temp-file cleaner. Reporting that as a failed key sends someone to
        # regenerate credentials that were never at fault.
        return {"ok": False, "environment": True,
                "error": f"the Google client library in this environment is "
                         f"broken, so the key could not be tested: {exc}. "
                         f"Reinstall it (pip install -r requirements.txt) and "
                         f"try again — this says nothing about the key itself."}
    except Exception as exc:  # noqa: BLE001 - shown to the operator verbatim
        return {"ok": False, "error": str(exc)[:400]}

    if ok:
        return {"ok": True,
                "msg": f"minted a token and called Drive as {admin} — this key "
                       f"works and delegation is granted"}

    # The three failures here need opposite fixes, so name them apart.
    low = msg.lower()
    if "unauthorized_client" in low:
        hint = ("the key is fine but its Client ID is not authorised in the "
                f"{tenant} Admin Console, or the scope line was pasted "
                "incompletely — see step 5")
    elif "invalid_grant" in low or "not found" in low:
        hint = f"{admin} does not exist in that domain"
    elif "active session is invalid" in low:
        hint = (f"{admin} is unreachable — suspended, awaiting a login "
                f"challenge, or the tenant's trial has expired")
    else:
        hint = msg[:220]
    return {"ok": False, "error": hint}
