"""
remove_tenant_setup.py
======================
Wipe a configured tenant's data and remove the setup itself.

The most destructive thing in this product, and deliberately the one with
the most explicit gate: it undoes a whole tenant setup in a single run.

What it does, in order
----------------------
  1. wipe the tenant's data       wipe_tenant.py, either side: everything,
                                  not only the seeded corpus
  2. remove the Cloud setup       teardown_tenant.run_teardown -- revoke the
                                  DWD grant, delete the GCP project
  3. forget the configuration     tenant_configs blanked, key file removed

Order matters and is not adjustable. The data wipe needs the credential
that step 2 destroys, so doing them the other way round leaves a tenant full
of data and no way left to reach it.

Why the order also means partial failure is survivable
------------------------------------------------------
Each step is independently re-runnable and reports its own outcome. A run
that wipes the data and fails to delete the project leaves a tenant that is
empty and still reachable -- annoying, and fixable by re-running. The
reverse would not be.

On a target, wipe_tenant resets the ledger for each service it emptied for
every user: the ledger says what is ON the target, and after a wipe that is
nothing. A service it could not empty keeps its ledger. A source wipe leaves
the ledger alone -- the copies it describes are still on the target.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys

import accounts_auth
import oauth_store
import teardown_tenant
from config import Settings

HERE = os.path.dirname(os.path.abspath(__file__))
PY_EXE = sys.executable


def _run(argv: list[str], env: dict | None = None) -> tuple[bool, str]:
    """Run a child and pass its output straight through.

    Streamed, not captured. capture_output=True buffers everything until the
    child exits, so a wipe of 200 users showed a job with an elapsed clock
    and no output and no percentage for its entire run -- while the seeder
    underneath was printing "[137/200] user: ... deleted" the whole time.

    webui's own _counter_progress_pct already reads exactly those lines and
    turns them into the progress bar. Nothing needed teaching; the lines
    simply never arrived.
    """
    tail: list[str] = []
    try:
        # Binary, and read through os.read: iterating a text pipe waits for
        # a newline, and the progress this exists to surface never sends
        # one. Live, a two-minute wipe of 200 users reached the transcript
        # as a single line, at the end -- one carriage-returned progress
        # line, rewritten in place 200 times and only broken at the very
        # end. Streaming it changed nothing on its own.
        proc = subprocess.Popen(argv, cwd=HERE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT,
                                env=env or os.environ)
    except Exception as exc:                    # noqa: BLE001
        return False, str(exc)[:200]

    def emit(raw: bytes) -> None:
        line = raw.decode("utf-8", "replace").rstrip()
        if not line:
            return
        print(line, flush=True)                 # -> this job's own transcript
        tail.append(line)
        del tail[:-40]

    buf = b""
    fd = proc.stdout.fileno()                   # type: ignore[union-attr]
    while True:
        chunk = os.read(fd, 4096)
        if not chunk:
            break
        buf += chunk
        parts = re.split(rb"[\r\n]", buf)
        buf = parts.pop()                       # keep the unterminated tail
        for raw in parts:
            emit(raw)
    emit(buf)
    rc = proc.wait()
    return rc == 0, (tail[-1][:200] if tail else "")


def remove(side: str, domain: str, admin_email: str, admin_password: str,
           account_id: int | None, project: str = "", client_id: str = "",
           wipe_data: bool = True, delete_setup: bool = True) -> dict:
    phases: list[dict] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        phases.append({"name": name, "status": "ok" if ok else "failed",
                       "detail": detail})

    st = Settings(account_id=account_id) if account_id else Settings()
    env = dict(os.environ, SANDBOX_MODE="true")
    if account_id:
        env["MIGRATION_DB"] = st.db_path

    if wipe_data:
        import domain_guard
        if domain_guard.is_government(domain):      # a renamed target may be written by its migration, never wiped
            raise ValueError(f"{domain} is a government domain; its data can never be wiped.")
        domain_guard.require_not_source(domain, st.source_domain)
        why = domain_guard.subjects_on(domain)      # another account's protected users live there
        if why:
            raise ValueError(why)
        if side == "source":
            raise ValueError("Source domains can never be wiped.")
        # Everything, on either side (wipe_tenant.py). The seeder's own reset, which this
        # used to run, deletes only the seeded corpus -- a wiped target kept its contacts,
        # tasks, Chat spaces and shared drives, and the ledger still called them migrated.
        ok, detail = _run([PY_EXE, "wipe_tenant.py", "--side", side,
                           "--confirm-domain", domain, "--yes"], env)
        add(f"wipe {side} data ({domain})", ok, detail)
        if not ok:
            # Stop. Removing the credential now would leave data behind with
            # nothing left that can reach it.
            add("remove Cloud setup", False,
                "skipped -- the data wipe failed, and removing the "
                "credential now would strand whatever is left")
            return {"ok": False, "phases": phases}

    torn_down, shared_key, left = True, False, ""
    if delete_setup and account_id:
        # What to remove is named by the key on file; the dashboard's call passed neither, so nothing was removed.
        import lifecycle
        path = (accounts_auth.get_tenant_config(account_id, side) or {}).get("sa_key_path") or ""
        k = lifecycle._key(path)
        project, client_id = project or k.get("project_id", ""), client_id or k.get("client_id", "")
        admin_email = admin_email or (st.source_admin if side == "source" else st.target_admin) or ""
        others = [c for c in lifecycle._configs() if (c["account_id"], c["side"]) != (account_id, side)]
        shared_key = bool(path) and any(c["sa_key_path"] == path for c in others)
        if project or client_id:
            left = lifecycle.key_in_use(project, client_id, exclude_account=account_id)
        if left:
            project = client_id = ""
        elif project and any(c["account_id"] == account_id and lifecycle._key(c["sa_key_path"]).get("project_id") == project
                             for c in others):
            # Both sides on one project (designz): deleting it would cut the other side off too.
            left, project = f"project {project} is also this migration's other side's", ""
        if left:
            add("Cloud project", True, f"left in place: {left}")
    if delete_setup and (project or client_id):
        res = teardown_tenant.run_teardown(project, client_id, admin_email,
                                           admin_password)
        for ph in res.get("phases", []):
            phases.append(ph)
        torn_down = bool(res.get("ok"))
    elif delete_setup and not left:
        add("remove Cloud setup", True,
            "nothing recorded to remove -- no project or client id on file")

    if delete_setup and account_id and not torn_down:
        # The key file and row are all that name the project and grant still there (lesson 154's class); running
        # this again finishes it, since what is already gone reads as done.
        add(f"forget {side} configuration", False, "kept -- the Cloud setup is not fully removed; run this again")
    elif delete_setup and account_id:
        try:
            cfg = accounts_auth.get_tenant_config(account_id, side) or {}
            key = cfg.get("sa_key_path") or ""
            accounts_auth.forget_tenant_config(account_id, side)
            removed = ""
            if side == "source":
                n = len(oauth_store.forget_users(os.path.join(HERE, "keys", str(account_id), "user-tokens")))
                removed = f", {n} personal sign-in(s) taken back" if n else ""
            if key and shared_key:
                removed += ", key file kept (in use elsewhere)"
            elif key:
                path = key if os.path.isabs(key) else os.path.join(HERE, key)
                try:
                    os.remove(path)
                    removed += ", key file deleted"
                except OSError:
                    removed += f", key file left at {key}"
            add(f"forget {side} configuration", True,
                f"tenant_configs blanked{removed}")
        except Exception as exc:                # noqa: BLE001
            add(f"forget {side} configuration", False, str(exc)[:200])

    return {"ok": all(p["status"] == "ok" for p in phases), "phases": phases}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[3])
    ap.add_argument("--side", choices=["source", "target"], required=True)
    ap.add_argument("--confirm-domain", required=True,
                    help="type the domain being removed; it must match the "
                         "configured one exactly")
    ap.add_argument("--admin-email", default="")
    ap.add_argument("--project", default="")
    ap.add_argument("--client-id", default="")
    ap.add_argument("--account-id", type=int)
    ap.add_argument("--keep-data", action="store_true",
                    help="remove the setup but leave the tenant's data")
    ap.add_argument("--keep-setup", action="store_true",
                    help="wipe the data but leave the project and grant")
    args = ap.parse_args(argv)

    st = Settings(account_id=args.account_id) if args.account_id else Settings()
    configured = st.source_domain if args.side == "source" else st.target_domain
    if args.confirm_domain.strip().lower() != (configured or "").lower():
        sys.exit(f"REFUSING: {args.confirm_domain!r} is not the configured "
                 f"{args.side} domain ({configured!r})")

    password = os.environ.get("DWD_PASSWORD", "")
    res = remove(args.side, configured, args.admin_email or "", password,
                 args.account_id, args.project, args.client_id,
                 wipe_data=not args.keep_data,
                 delete_setup=not args.keep_setup)
    for ph in res["phases"]:
        mark = {"ok": "ok  ", "failed": "FAIL"}.get(ph["status"], "??  ")
        print(f"  {mark} {ph['name']}" + (f"  {ph['detail']}" if ph["detail"] else ""))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
