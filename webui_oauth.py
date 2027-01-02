"""OAuth: the flow a non-technical admin can complete (moved out of webui.py by concern, 16 Dec 2026).

Functions only: classes and state stay in webui and every one of its names is reached through `core`, so a test
that monkeypatches webui still reaches them. Imported by webui where this section was."""
from __future__ import annotations

import json
import logging
import os

import webui as core


def _oauth_config(settings):
    """The client secrets are the *vendor's*, created once -- not something a
    tenant admin ever has to make."""
    path = settings.oauth_client_secrets
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def oauth_status() -> dict:
    from config import Settings
    import oauth_store

    st = Settings()
    store = oauth_store.TokenStore(st.oauth_token_dir)
    return {
        "configured": core._oauth_config(st) is not None,
        "client_secrets_path": st.oauth_client_secrets,
        "auth_mode": st.auth_mode,
        "source": store.describe("source"),
        "target": store.describe("target"),
    }


def oauth_begin(tenant: str, port: int) -> dict:
    from config import Settings, source_scopes, target_scopes
    import oauth_store

    st = Settings()
    cfg = core._oauth_config(st)
    if not cfg:
        return {"ok": False, "error":
                f"no OAuth client secrets at {st.oauth_client_secrets} -- "
                f"create one OAuth client ID (Desktop or Web) in any GCP "
                f"project and save the JSON there. This is done once, by you, "
                f"not by each tenant."}
    scopes = (source_scopes(st) if tenant == "source" else target_scopes(st))
    redirect = f"http://localhost:{port}/oauth/callback"
    try:
        flow = oauth_store.build_flow(cfg, scopes, redirect)
        url = oauth_store.authorization_url(flow)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    core._FLOWS[tenant] = flow
    return {"ok": True, "url": url}


def oauth_finish(tenant: str, full_url: str) -> dict:
    import oauth_store
    from config import Settings

    flow = core._FLOWS.get(tenant)
    if flow is None:
        return {"ok": False, "error": "no sign-in in progress for that tenant"}
    try:
        flow.fetch_token(authorization_response=full_url)
        creds = flow.credentials
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}

    if not creds.refresh_token:
        # Without this the migration dies an hour in, when the access token
        # expires and there is nothing to renew it with.
        return {"ok": False, "error":
                "Google returned no refresh token. Remove this app's access at "
                "myaccount.google.com/permissions and try again."}

    account = domain = ""
    try:
        from googleapiclient.discovery import build as _build
        import google_auth_httplib2, httplib2
        http = google_auth_httplib2.AuthorizedHttp(creds, http=httplib2.Http(timeout=30))
        me = _build("drive", "v3", http=http, cache_discovery=False
                    ).about().get(fields="user").execute()
        account = (me.get("user") or {}).get("emailAddress", "")
        domain = account.split("@")[-1] if account else ""
    except Exception:  # noqa: BLE001 - identity is a nicety, not required
        logging.getLogger(core.__name__).debug("ignored an error", exc_info=True)

    st = Settings()
    oauth_store.TokenStore(st.oauth_token_dir).save(
        tenant, oauth_store.credentials_to_dict(creds, account, domain))
    return {"ok": True, "account": account, "domain": domain}
