"""Consent before a guided migration (17 Dec 2026): the operator ticks the checklist and sends it; a supervisor (a
superadmin) approves or disapproves it with a note. The guided setup opens only on an approved one. Nothing is emailed:
the supervisor finds pending requests on the Approvals page. Handlers only; state in control_plane_db.consent_requests."""
from __future__ import annotations

import accounts_auth
import control_plane_db as cpdb

import api_server as core

app = core.app


@app.get("/api/v2/consent")
async def consent_state(account_id: int | None = None, op: core.Operator = core.Depends(core.operator)):
    """The newest checklist sent for this migration, or null."""
    core.require_login(op)
    aid = account_id if account_id is not None else op.account_id
    core._require_account_access(aid, op)
    return {"request": await core._off_loop(cpdb.latest_consent, aid)}


@app.post("/api/v2/consent")
async def consent_send(body: dict, op: core.Operator = core.Depends(core.operator)):
    """Send the ticked checklist to a supervisor. Every item must be ticked; a pending one is replaced."""
    core.require_login(op)
    aid = body.get("account_id") if body.get("account_id") is not None else op.account_id
    core._require_account_access(aid, op)
    items = body.get("items") or []
    if not items or not all(isinstance(i, dict) and i.get("title") and i.get("ticked") is True for i in items):
        raise core.HTTPException(400, "every item on the checklist must be ticked")
    items = [{"title": str(i["title"])[:200], "detail": str(i.get("detail") or "")[:1000]} for i in items]
    return {"request": await core._off_loop(cpdb.request_consent, aid, op.name, items, str(body.get("note") or "")[:2000])}


@app.get("/api/v2/consent/requests")
async def consent_requests(status: str | None = "pending", op: core.Operator = core.Depends(core.operator)):
    """For a supervisor: the requests to decide (status=pending), or all of them (status empty). Each names its client,
    and says when the caller sent it themselves (`mine`): another supervisor decides that one."""
    core.require_login(op); core.require_superadmin(op)

    def read() -> list[dict]:
        return [{**r, "client": (accounts_auth.get_account(r["account_id"]) or {}).get("name") or f"Migration {r['account_id']}",
                 "mine": r["requested_by"] == op.name} for r in cpdb.consents(status or None)]
    return {"requests": await core._off_loop(read)}


@app.post("/api/v2/consent/{request_id}/decide")
async def consent_decide(request_id: int, body: dict, op: core.Operator = core.Depends(core.operator)):
    """Approve or disapprove. Refused for the person who sent it: a supervisor never signs off their own request."""
    core.require_login(op); core.require_superadmin(op)
    approve = body.get("approve")
    if not isinstance(approve, bool):
        raise core.HTTPException(400, "approve must be true or false")
    note = str(body.get("note") or "")[:2000]
    if not approve and not note.strip():
        raise core.HTTPException(400, "say why it is disapproved, so the operator knows what to fix")
    got = await core._off_loop(cpdb.decide_consent, request_id, op.name, approve, note)
    if got == "unknown":
        raise core.HTTPException(404, "no such request")
    if got == "decided":
        raise core.HTTPException(409, "this request was already decided")
    if got == "self":
        raise core.HTTPException(409, "you sent this request; another supervisor must decide it")
    return {"id": request_id, "status": got}
