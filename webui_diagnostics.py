"""The live diagnostic panel (Groq active log) (moved out of webui.py by concern, 16 Dec 2026).

Functions only: classes and state stay in webui and every one of its names is reached through `core`, so a test
that monkeypatches webui still reaches them. Imported by webui where this section was."""
from __future__ import annotations

import json
import logging
import os

import webui as core


def groq_api_key() -> str:
    from wizard import load_env

    return load_env(core.ENV_PATH).get("GROQ_API_KEY", "")


def save_groq_key(key: str) -> str:
    """Persist the Groq API key to env.sh, case-preserved."""
    key = (key or "").strip()
    if not key:
        return "Groq API key is required"
    core.write_config_raw({"GROQ_API_KEY": key})
    return ""


def _groq_analyze_log(tail: str, prompt: str, key: str) -> tuple[str, str]:
    """
    Send the log tail to Groq and return (markdown_summary, error).
    Uses urllib only — this file is deliberately stdlib-only.
    """
    url = "https://api.groq.com/openai/v1/chat/completions"
    system = (
        "You are a migration engineer's diagnostic assistant. The user runs a "
        "Google Workspace data migration. You are given the tail of its log "
        "and the run's headline metrics. Produce a concise, actionable "
        "summary in Markdown with three sections if any content matches: "
        "**Status** (one or two lines: healthy or not, and why), **Errors** "
        "(every distinct FAILED/WARNING line, deduplicated, with the count "
        "and the one-line cause), and **Benchmark** (rates, latencies, "
        "progress). If there is nothing notable, say so in one line. Do not "
        "invent failures. Quote the actual log lines when you cite something."
    )
    body = json.dumps({
        "model": core.GROQ_MODEL,
        "temperature": 0,
        "max_tokens": 700,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": f"{prompt}\n\n---- LOG TAIL ----\n{tail}"},
        ],
    }).encode()
    req = core.urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}"},
    )
    try:
        with core.urllib.request.urlopen(req, timeout=90) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except core.urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001
            logging.getLogger(core.__name__).debug("ignored an error", exc_info=True)
        return "", f"Groq API error {exc.code}: {detail or exc.reason}"
    except Exception as exc:  # noqa: BLE001 - network/urllib failures
        return "", f"could not reach Groq: {exc}"
    try:
        return data["choices"][0]["message"]["content"], ""
    except (KeyError, IndexError, TypeError):
        return "", f"unexpected Groq response: {str(data)[:200]}"


def _groq_run_summary() -> str:
    """The headline numbers the panel always sends alongside the log tail."""
    parts = []
    try:
        payload = core.snapshot_payload()
        t = (payload.get("snapshot") or {}).get("totals") or {}
        parts.append(
            f"- Progress: {t.get('items_done', 0)}/{t.get('items_expected', '?')} "
            f"items, {t.get('users_done', 0)}/{t.get('users', 0)} users, "
            f"{t.get('items_failed', 0)} failed, {t.get('bytes_moved', 0)} bytes moved"
        )
    except Exception:  # noqa: BLE001 - a metrics hiccup must not kill the panel
        logging.getLogger(core.__name__).debug("ignored an error", exc_info=True)
    try:
        import metrics

        s = metrics.METRICS.snapshot()
        if s.get("calls"):
            parts.append(
                f"- API: {s['calls']:,} calls, {s['requests_per_sec']:.2f} req/s "
                f"across {s['workers']} workers, p50 {s['p50'] * 1000:.0f}ms "
                f"p95 {s['p95'] * 1000:.0f}ms p99 {s['p99'] * 1000:.0f}ms, "
                f"{s['retries']:,} retries, {s['failures']:,} failures"
            )
    except Exception:  # noqa: BLE001
        logging.getLogger(core.__name__).debug("ignored an error", exc_info=True)
    return "\n".join(parts)


def _save_run_state() -> None:
    try:
        tmp = core._RUN_STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(core._RUN_STATE, fh)
        os.replace(tmp, core._RUN_STATE_PATH)          # atomic; never a half file
    except OSError as exc:                        # noqa: BLE001
        # A read-only or full disk must not take the endpoint down with it --
        # the toggle still applies to this process, it just will not survive.
        core.log.warning("could not persist run state: %r", exc)


def _load_run_state() -> None:
    """Merge the saved choices over the defaults.

    Merged rather than replaced, so a key added in a later version gets its
    default instead of being absent, and a file written by an older one does
    not resurrect a setting that no longer exists. A Chat tick is not carried
    over: one client asked for it, and this file serves every client.
    """
    try:
        with open(core._RUN_STATE_PATH, encoding="utf-8") as fh:
            saved = json.load(fh)
    except (OSError, ValueError):
        return
    if not isinstance(saved, dict):
        return
    for k, v in saved.items():
        if k not in core._RUN_STATE:
            continue                              # dropped setting; ignore it
        if isinstance(core._RUN_STATE[k], dict) and isinstance(v, dict):
            core._RUN_STATE[k].update(
                {sk: sv for sk, sv in v.items() if sk in core._RUN_STATE[k] and sk != "chat"})
        elif type(v) is type(core._RUN_STATE[k]):
            core._RUN_STATE[k] = v


def set_toggles(body: dict) -> dict:
    """Apply the launch toggles sent by the toolbar."""
    dry = body.get("dry_run")
    if dry is not None:
        core._RUN_STATE["dry_run"] = bool(dry)
    rewrite = body.get("rewrite_drive_links")
    if rewrite is not None:
        if rewrite and core._RUN_STATE.get("mail_transport") == "dms":
            # Refused rather than accepted-and-ignored: under DMS this
            # setting has no code path to run in.
            core._RUN_STATE["rewrite_drive_links"] = False
            core._RUN_STATE["last_note"] = (
                "Drive-link rewriting needs the engine to carry the mail. "
                "Switch 'Mail carried by' to This engine first.")
        else:
            core._RUN_STATE["rewrite_drive_links"] = bool(rewrite)
            core._RUN_STATE.pop("last_note", None)
    redo = body.get("redo_unrewritten_links")
    if redo is not None:
        if redo and not core._RUN_STATE.get("rewrite_drive_links"):
            # Refused rather than accepted-and-ignored: with rewriting off a
            # redo trashes the target copy and inserts an identical one.
            core._RUN_STATE["redo_unrewritten_links"] = False
            core._RUN_STATE["last_note"] = (
                "Redo needs Drive-link rewriting on -- otherwise it would "
                "replace each message with an identical copy. Turn rewriting "
                "on first.")
        else:
            core._RUN_STATE["redo_unrewritten_links"] = bool(redo)
            core._RUN_STATE.pop("last_note", None)
    users = body.get("users")
    if users is not None:
        core._RUN_STATE["users"] = str(users).strip()
    transport = body.get("mail_transport")
    if transport in ("engine", "dms", "split"):
        core._RUN_STATE["mail_transport"] = transport
        if transport == "split":
            # Split exists to rewrite links, so it turns rewriting on rather
            # than leaving the operator to discover the combination that
            # makes it worth doing.
            core._RUN_STATE["rewrite_drive_links"] = True
            core._RUN_STATE["last_note"] = (
                "Drive-link rewriting turned on: split mode migrates only the "
                "mail that carries a link, which is the mail worth rewriting. "
                "Run the engine pass first, then the DMS import -- DMS dedupes "
                "on Message-ID, so it will skip what the engine already moved.")
        elif transport == "dms" and core._RUN_STATE.get("rewrite_drive_links"):
            # DMS never passes a message through gmail_engine -- Google
            # copies the bytes and we never hold them -- so link rewriting
            # cannot run at all under it. Leaving the switch on would be a
            # flag that silently does nothing, which is the failure the
            # ordering guard exists to prevent; making it off and saying so
            # is the honest version of the same rule.
            core._RUN_STATE["rewrite_drive_links"] = False
            core._RUN_STATE["last_note"] = (
                "Drive-link rewriting was turned off: DMS hands the mail to "
                "Google, so nothing here ever holds a message to rewrite. "
                "Links in DMS-imported mail keep pointing at the source.")
        else:
            core._RUN_STATE.pop("last_note", None)
    days = body.get("delta_days")
    if days is not None:
        try:
            core._RUN_STATE["delta_days"] = max(1, int(days))
        except (TypeError, ValueError):
            pass
    svcs = body.get("services")
    if isinstance(svcs, dict):
        for k in core._RUN_STATE["services"]:
            if k in svcs:
                core._RUN_STATE["services"][k] = bool(svcs[k])
    core._save_run_state()
    return {"ok": True, "toggles": dict(core._RUN_STATE)}


def _account_env(account_id: int | None, base: dict | None = None) -> dict:
    """Point a child process at one account's tenants and ledger.

    Every ACTIONS button ran with plain gcloud_env(), which is env.sh --
    so a signed-in tenant pressing "Check seed accounts" got a report about
    c.example.com, the placeholder domain, and five users named alice
    through erin that have never existed. Confirmed live from the UI:

        Checking 5 account(s) in c.example.com as admin@c.example.com ...
          MISS alice@c.example.com -> invalid_grant

    while that account's own source tenant was source.rohitrokaya.com.np
    with 201 users. Everything the buttons did -- discover, provision,
    migrate, verify, report -- was aimed at the same wrong place.

    Both sides, because these actions span them: migrate reads source and
    writes target, and a half-overlaid environment is how you migrate one
    tenant's users into another tenant's placeholder.

    NOTE: this sets MIGRATION_DB, so a child pointed here must NOT also be
    passed --account-id -- control_plane_db._db_path() is Settings().db_path
    and would follow it into the per-account ledger looking for
    tenant_configs. See wipe_target_argv.
    """
    env = dict(base) if base is not None else core.gcloud_env()
    if account_id is None:
        return env
    from config import Settings

    st = Settings(account_id=account_id)
    env.update(SOURCE_DOMAIN=st.source_domain, TARGET_DOMAIN=st.target_domain,
               SOURCE_ADMIN=st.source_admin, TARGET_ADMIN=st.target_admin,
               SOURCE_SA_KEY=st.source_sa_key, TARGET_SA_KEY=st.target_sa_key,
               MIGRATION_DB=st.db_path)
    return env


def _dms_pilot_argv(account_id: int | None, body: dict, argv: list) -> tuple[list, str]:
    """A DMS import for a FEW users, optionally as a fresh import: `users` (source addresses, each one of this
    account's own) and `fresh`. A fresh import deletes the console's finished import first, so it is allowed
    only for a short list, never for a whole tenant from a button. Without `users` the argv is unchanged."""
    users = [str(u).strip().lower() for u in (body.get("users") or []) if str(u).strip()]
    fresh = bool(body.get("fresh"))
    if not users:
        return argv, ("a fresh import needs the users it is for" if fresh else "")
    if len(users) > core.DMS_PILOT_MAX_USERS:
        return argv, f"a pilot import takes at most {core.DMS_PILOT_MAX_USERS} users"
    from config import Settings
    from db import MigrationDB
    db = MigrationDB(Settings(account_id=account_id).db_path)
    try:
        ledger = {r["source_email"].lower(): r["target_email"] for r in db.all_identities() if r["entity_type"] == "user"}
    finally:
        db.close()
    unknown = [u for u in users if u not in ledger]
    if unknown:
        return argv, "not users of this account: " + ", ".join(unknown)
    import csv
    import hashlib
    rows = sorted((u, ledger[u]) for u in users)
    tag = hashlib.sha256("\n".join(",".join(r) for r in rows).encode()).hexdigest()[:8]
    d = os.path.join(core.HERE, "logs", "dms", "_none" if account_id is None else str(account_id))
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"pilot-{len(rows)}u-{tag}.csv")
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(("source_email", "target_email"))
        w.writerows(rows)
    return argv + ["--identities", path] + (["--fresh-import"] if fresh else []), ""


def _ab_matrix_argv(account_id: int | None, body: dict, argv: list) -> tuple[list, str]:
    """The speed matrix takes exactly one of this account's own source users."""
    users = [str(u).strip().lower() for u in (body.get("users") or []) if str(u).strip()]
    if len(users) != 1:
        return argv, "name exactly one source user for the speed matrix"
    from config import Settings
    from db import MigrationDB
    db = MigrationDB(Settings(account_id=account_id).db_path)
    try:
        known = {r["source_email"].lower() for r in db.all_identities() if r["entity_type"] == "user"}
    finally:
        db.close()
    if users[0] not in known:
        return argv, "not a user of this account: " + users[0]
    return argv + ["--user", users[0]], ""


def _dms_env(account_id: int | None) -> dict:
    """Environment for the DMS browser run: the account's tenants plus a
    headless display and the admin login the Admin console requires.

    The super-admin password is not an API credential Bitport otherwise
    holds, so it lives in a root-only file (mode 600, outside the checkout)
    read only here, never passed on argv where `ps` could see it. DWD_EMAIL
    defaults to the account's target admin so only the secret needs storing.
    """
    env = core._account_env(account_id)
    env.setdefault("DISPLAY", os.getenv("BITPORT_XVFB_DISPLAY", ":99"))
    env.setdefault("DWD_EMAIL", env.get("TARGET_ADMIN", ""))
    stored: dict[str, str] = {}
    # The account's own logins first (lesson 8: dwd.env holds ONE pair's, so any other account's import had to be
    # started by hand): /etc/bitport/accounts/<id>.env, root-only, the same KEY=value lines. dwd.env is the fallback.
    own = os.path.join(os.getenv("BITPORT_ACCOUNT_LOGINS", "/etc/bitport/accounts"), f"{account_id}.env")
    for path in ([own] if account_id is not None else []) + [core.DWD_ENV_FILE]:
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        stored[k.strip()] = v.strip()
            break
        except FileNotFoundError:
            continue
    # The file holds ONE pair's admin logins. They are used only for that pair: a login named for another
    # domain means the file is not this account's. Laid over whichever account asked, account 2's DMS got
    # account 3's source admin and typed account 3's target password into gorkhatweed's sign-in (8 Nov 2026).
    def _domain(address: str) -> str:
        return (address or "").rsplit("@", 1)[-1].strip().lower()
    src_ok = not stored.get("DWD_EMAIL_SOURCE") or _domain(stored["DWD_EMAIL_SOURCE"]) == (env.get("SOURCE_DOMAIN") or "").lower()
    tgt_ok = not stored.get("DWD_EMAIL") or _domain(stored["DWD_EMAIL"]) == (env.get("TARGET_DOMAIN") or "").lower()
    if src_ok and tgt_ok:
        env.update(stored)
    # The Admin console the DMS signs in to is the TARGET's, and dwd_helper
    # reads only the generic DWD_PASSWORD. Taking it from the side-specific key
    # means the file need not carry a generic one -- which admin_secrets would
    # also hand to a SOURCE-side sign-in as its fallback.
    if not env.get("DWD_PASSWORD") and env.get("DWD_PASSWORD_TARGET"):
        env["DWD_PASSWORD"] = env["DWD_PASSWORD_TARGET"]
    return env


def _phase_argv(base: list) -> list:
    """The phased run, limited to the services actually toggled on.

    phases.py takes --phase, so the toggles can drive it the same way they
    drive migrate. Without this the full-scope button always ran Gmail, and
    there was no way to say "everything except mail" from the UI -- which is
    exactly what you need when Google's own Data Import tool owns the
    mailboxes and the engine should not touch them.

    The phases are always named explicitly. They used to be gated
    indirectly through MIGRATE_CHAT/CONTACTS/TASKS in the environment, which
    meant the argv in the job log claimed to run every phase while the env
    quietly dropped three of them. Naming them makes the log match the run.

    An empty selection falls back to the unfiltered argv rather than
    silently migrating nothing.
    """
    on = [k for k in core.PHASE_ORDER if core._RUN_STATE["services"].get(k)]
    if not on:
        return list(base)
    argv = list(base)
    for k in on:
        argv += ["--phase", k]
        if k == "drive":
            # shared drives are Drive data with no owning user, so they ride
            # with Drive rather than getting a checkbox of their own.
            argv += ["--phase", "shared_drives"]
    return argv


def _action_argv(name: str) -> list:
    """Fixed argv for most actions; migrate/delta follow the launch toggles
    (dry-run + selected services), exactly like the TUI's m/x keys."""
    spec = core.ACTIONS[name]
    if name in ("phased_migrate", "phased_count_only"):
        return core._phase_argv(spec["argv"])
    if name not in core._LAUNCH_KEYS:
        return list(spec["argv"])
    chosen = [k for k, v in core._RUN_STATE["services"].items() if v]
    # Only full DMS takes gmail off the engine. Split needs the engine to run
    # gmail -- that is the half doing the rewriting.
    if core._RUN_STATE.get("mail_transport") == "dms" and "gmail" in chosen:
        # DMS owns the mail, so the engine must not also copy it. Enforced
        # here rather than trusted to whoever set the service switches: the
        # duplicate this prevents is one a user sees in their own inbox.
        chosen = [c for c in chosen if c != "gmail"]
    argv = [core.PY, "main.py", "migrate" if name == "migrate" else "delta"]
    if chosen:
        argv += ["--services", ",".join(chosen)]
    if name == "delta":
        argv += ["--days", str(core._RUN_STATE.get("delta_days") or 2)]
    for u in [x.strip() for x in (core._RUN_STATE.get("users") or "").split(",")]:
        if u:
            argv += ["--user", u]
    if core._RUN_STATE["dry_run"]:
        argv.insert(2, "--dry-run")
    return argv


def _launch_env(base: dict) -> dict:
    """Toggles that travel as environment rather than argv.

    main.py has no --rewrite-drive-links flag; the engine reads the setting
    off Settings(), which reads the environment. Threading it through here
    keeps the toggle a per-run choice instead of something that has to be
    edited into env.sh by hand and then remembered about.
    """
    env = dict(base)
    env["REWRITE_DRIVE_LINKS"] = (
        "true" if core._RUN_STATE.get("rewrite_drive_links") else "false")
    env["MAIL_ONLY_WITH_LINKS"] = (
        "true" if core._RUN_STATE.get("mail_transport") == "split" else "false")
    env["REDO_UNREWRITTEN_LINKS"] = (
        "true" if core._RUN_STATE.get("redo_unrewritten_links") else "false")
    return env
