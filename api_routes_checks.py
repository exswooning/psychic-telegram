"""AI diagnostics, coverage audit, DWD scope status (moved out of api_server.py by concern, 16 Dec 2026).

Handlers only: their helpers, request models and state stay in api_server and every one of its names is reached through `core`, so a test
that monkeypatches api_server still reaches them. Imported by api_server where this section was."""
from __future__ import annotations

import ai_diagnostics
import control_plane_db as cpdb
import json
import logging
import os
import subprocess
import time

import api_server as core

app = core.app


@app.get("/api/v2/ai/status")
async def ai_status(op: core.Operator = core.Depends(core.operator)):
    """Whether the AI diagnostics key is configured, the model, and the log it would read."""
    core.require_reader(op)
    def _s() -> dict:
        key = core._groq_key()
        return {"configured": bool(key),
                "keyMask": (key[:4] + "•" * 10) if key else "",
                "model": ai_diagnostics.DEFAULT_MODEL,
                "logFile": os.path.basename(core._newest_log() or "") or None}
    return await core._off_loop(_s)


@app.post("/api/v2/ai/key")
async def ai_save_key(body: core.SaveAiKey, op: core.Operator = core.Depends(core.operator)):
    """Writes a credential to env.sh, so admin-only and audited like any
    other write -- but it changes nothing in either tenant."""
    def _save() -> tuple[bool, str]:
        ai_diagnostics.write_key(core._env_path(), body.key)
        return True, "Groq key saved to env.sh"
    return await core._gated(op, "ai.save_key", body, "env.sh", _save, extra_check=core.require_superadmin)


@app.post("/api/v2/ai/context")
async def ai_context(body: core.AnalyzeRequest,
                     op: core.Operator = core.Depends(core.operator)):
    """The exact payload analyze would send, without sending it.

    Separate endpoint on purpose: the log tail carries real user addresses
    and real file names, and an operator is entitled to read what leaves
    the building before it does.
    """
    core.require_superadmin(op)      # the box's newest log and its control plane: every client's, not the caller's

    def _c() -> dict:
        ctx = ai_diagnostics.gather_context(
            cpdb._db_path(), core._newest_log(), body.since_iso)
        return {"context": ctx, "chars": len(ctx)}
    return await core._off_loop(_c)


@app.post("/api/v2/ai/analyze")
async def ai_analyze(body: core.AnalyzeRequest, op: core.Operator = core.Depends(core.operator)):
    """Read-only, so viewers may run it -- but it does ship log content to a
    third party, so who ran it is recorded."""
    core.require_superadmin(op)      # the box's newest log and its control plane: every client's, not the caller's
    def _run() -> dict:
        key = core._groq_key()
        ctx = ai_diagnostics.gather_context(
            cpdb._db_path(), core._newest_log(), body.since_iso)
        md, err = ai_diagnostics.analyze(ctx, key, body.prompt)
        return {"markdown": md, "error": err, "context": ctx,
                "model": ai_diagnostics.DEFAULT_MODEL,
                "actor": op.name}
    result = await core._off_loop(_run)
    try:
        await core._off_loop(
            cpdb.begin_action, op.name, op.role, "ai.analyze",
            f"sent {len(result['context'])} chars of live state to Groq",
            "groq")
    except Exception:  # noqa: BLE001 - the audit row must not break the panel
        logging.getLogger(core.__name__).debug("ignored an error", exc_info=True)
    return result


@app.post("/api/v2/coverage/start")
async def coverage_start(body: core.StartCoverage, op: core.Operator = core.Depends(core.operator)):
    """Start the coverage audit: which supported data types the source actually holds."""
    aid = core._resolve_account(body, op)

    def _launch() -> tuple[bool, str]:
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        out = os.path.join(core._coverage_log_dir(), f"coverage-{stamp}.json")
        err = os.path.join(core._coverage_log_dir(), f"coverage-{stamp}.err")
        argv = [core.PY, "coverage_audit.py", "--json", "--allow-absent"]
        if aid is not None:        # the caller's own ledger, never the legacy one (an account's source is not the default's)
            argv += ["--account-id", str(aid)]
        with open(out, "wb") as o, open(err, "wb") as e:
            proc = subprocess.Popen(argv, cwd=core.HERE, stdout=o, stderr=e,
                                    stdin=subprocess.DEVNULL,
                                    start_new_session=True)
        return True, f"coverage audit started pid {proc.pid} -> {out}"
    return await core._gated(op, "coverage.start", body, "source", _launch)


@app.get("/api/v2/coverage/status")
async def coverage_status(op: core.Operator = core.Depends(core.operator)):
    # Operator tooling, same rule as the other status reads.
    """The coverage audit: whether it is running, and its newest result."""
    core.require_reader(op)
    def _check() -> dict:
        ps = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True,
                            text=True).stdout
        running = any("coverage_audit.py" in ln and "grep" not in ln
                      for ln in ps.splitlines())

        d = core._coverage_log_dir()
        candidates = sorted(
            (f for f in os.listdir(d) if f.startswith("coverage-") and f.endswith(".json")),
            reverse=True)
        if not candidates:
            return {"running": running, "result": None}
        latest = os.path.join(d, candidates[0])
        try:
            with open(latest, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            # A run that is still writing, or crashed mid-write. Neither is
            # an error worth surfacing over `running`, which already tells
            # the caller whether to expect the file to change.
            return {"running": running, "result": None}
        rows = data.get("rows", [])
        return {
            "running": running,
            "file": candidates[0],
            "result": {
                "rows": rows,
                "counts": {
                    "covered": sum(1 for r in rows if r["verdict"] == "COVERED"),
                    "absent": sum(1 for r in rows if r["verdict"] == "ABSENT"),
                    "unprobed": sum(1 for r in rows if r["verdict"] == "UNPROBED"),
                },
                "errors": (data.get("totals") or {}).get("errors", {}),
                "externalSharedWithMe":
                    (data.get("totals") or {}).get("external_shared_with_me", 0),
                "migrateExternalShares":
                    (data.get("totals") or {}).get("migrate_external_shares", False),
            },
        }
    return await core._off_loop(_check)


@app.get("/api/v2/dwd/status")
async def dwd_status(tenant: str = "source", account_id: int | None = None,
                     op: core.Operator = core.Depends(core.operator)):
    # require_admin, not require_login: these keep the documented
    # X-Operator path working for an SSH-tunnel operator with no
    # SaaS account, while still refusing a caller presenting nothing
    # at all -- which is how the OAuth client id and this tenant's
    # granted scopes were readable from the public internet.
    """A tenant's domain-wide delegation: its client ID and which scopes are actually authorised."""
    core.require_reader(op)
    if tenant not in ("source", "target"):
        raise core.HTTPException(400, "tenant must be source or target")
    # Explicit account_id, not just op.account_id: a superadmin reading this
    # while looking at a domain SeedDomainPicker surfaced from a DIFFERENT
    # account (that picker lists every account's, by design) got THEIR OWN
    # key path back -- one layer short of the bug already fixed once below,
    # which only covered a lone SaaS tenant reading its own delegation.
    target_account = account_id if account_id is not None else op.account_id
    core._require_account_access(target_account, op)

    def _check() -> dict:
        try:
            import verify_scopes
            from config import Settings

            # Scoped to the CALLER's account by default. This read bare
            # Settings(), so every SaaS account was shown the legacy env.sh
            # tenant's delegation instead of its own -- and since those are
            # different tenants, the answer was a confident "0/N scopes
            # live, all missing" for delegation that was demonstrably
            # working. Confirmed live: this endpoint reported 0/14 for
            # account 7's source while that same key impersonated two of
            # its users and read their mailboxes in the same minute.
            s = Settings(account_id=target_account)
            key, subject = verify_scopes._key_and_subject(s, tenant)
            if not os.path.isfile(key):
                return {"tenant": tenant, "checked": False,
                       "error": f"no service-account key at {key}"}
            if not subject:
                return {"tenant": tenant, "checked": False,
                       "error": f"{tenant.upper()}_ADMIN is not set"}
            scopes = verify_scopes.required_scopes(s, tenant)
            rows = verify_scopes.verify(s, tenant, scopes)
            if verify_scopes.unanswered(rows):
                return {"tenant": tenant, "checked": False, "error": verify_scopes.unanswered(rows)}
            missing = [r["scope"] for r in rows if not r["ok"]]
            client_id = ""
            try:
                with open(key, encoding="utf-8") as fh:
                    client_id = json.load(fh).get("client_id", "")
            except (OSError, ValueError):
                pass

            # An API can be ENABLED and still unusable -- Chat needs an app
            # configured in the console before it stops 404ing. Surfaced
            # here so the panel does not show all-green over a service that
            # cannot make a single call.
            caveats = []
            try:
                import ensure_apis
                api_res = ensure_apis.ensure(s, tenant, do_enable=False)
                for api, note in ensure_apis.NEEDS_CONSOLE_CONFIG.items():
                    if api_res.get("states", {}).get(api) != "ENABLED":
                        continue
                    # Chat is the only entry, and it can now be ASKED rather
                    # than assumed. The static note fired for every tenant
                    # forever -- identical before and after somebody did the
                    # console step -- so it could never confirm one was done
                    # and people learned to skim it. It sat over a 200-user
                    # seed that produced 193 chat 404s.
                    if api == "chat.googleapis.com":
                        usable, why = ensure_apis.chat_app_configured(s, tenant)
                        if usable is True:
                            continue          # genuinely fine: say nothing
                        note = why if usable is False else note
                    caveats.append({"api": api, "note": note})
            except Exception:      # noqa: BLE001 - advisory only
                logging.getLogger(core.__name__).debug("ignored an error", exc_info=True)

            return {"tenant": tenant, "checked": True, "clientId": client_id,
                    "live": len(rows) - len(missing), "total": len(rows),
                    "missing": missing, "caveats": caveats}
        except Exception as exc:      # noqa: BLE001 - report, do not 500
            return {"tenant": tenant, "checked": False, "error": str(exc)[:200]}
    return await core._off_loop(_check)
