"""Drive in batches under Google's daily copy limit (moved out of api_server.py by concern, 16 Dec 2026).

Handlers only: their helpers, request models and state stay in api_server and every one of its names is reached through `core`, so a test
that monkeypatches api_server still reaches them. Imported by api_server where this section was."""
from __future__ import annotations

import hmac
import json
import threading

import api_server as core

app = core.app


@app.get("/api/v2/whatsapp/webhook")
async def whatsapp_verify(request: core.Request):
    """WhatsApp Cloud API webhook handshake: answers Meta's challenge when the verify token matches."""
    q, env = request.query_params, core._whatsapp_env()
    token = env.get("WHATSAPP_VERIFY_TOKEN", "")
    if q.get("hub.mode") == "subscribe" and token and hmac.compare_digest(q.get("hub.verify_token", ""), token):
        return core.Response(q.get("hub.challenge", ""), media_type="text/plain")
    raise core.HTTPException(403, "verification failed")


@app.post("/api/v2/whatsapp/webhook")
async def whatsapp_inbound(request: core.Request):
    """WhatsApp messages in: a signed request asking for STATUS gets that client's migration update sent back."""
    import client_update
    body = await request.body()
    if not client_update.verify_signature(body, request.headers.get("x-hub-signature-256"),
                                          core._whatsapp_env().get("WHATSAPP_APP_SECRET", "")):
        raise core.HTTPException(403, "bad signature")
    try:
        wanted = client_update.asked(json.loads(body or b"{}"))
    except ValueError:
        wanted = []
    for account_id, number in wanted:
        def reply(a=account_id, n=number):
            try:
                core.log.info("whatsapp STATUS for account %s: %s", a, client_update.answer(a, n))
            except Exception as exc:      # noqa: BLE001 - Meta only needs the 200; the failure is logged
                core.log.warning("whatsapp STATUS for account %s failed: %s", a, exc)
        threading.Thread(target=reply, daemon=True, name=f"whatsapp-{account_id}").start()
    return {"ok": True}
