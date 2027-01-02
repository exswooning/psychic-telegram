"""Which side owns the daily copy limit? A 200 MB upload and an in-tenant copy, first on the target, then on the source.

    python scripts/ops/limit_probe.py --account-id 5            # run at a cap stop: the answer only shows while Google is refusing
    python scripts/ops/limit_probe.py --account-id 5 --no-source   # the target side only: writes nothing to the source
    python scripts/ops/limit_probe.py --account-id 5 --pull        # also: may a TARGET user copy a source file while the source is refused?

Measured on a. -> b. (6 Dec 2026): the target accepted both, the source accepted the upload but refused the copy -- the limit is on
copies made on the source tenant, so a download-and-upload route into the target is not under it.

Safety, because the source side writes: it refuses unless the source is a declared sandbox (never a customer or a government
domain), refuses while any job of the account runs, deletes every test file in a `finally` (and looks for strays by name), and --
the step that was skipped once and stopped a run -- takes a NEW source-guard baseline right after writing to the source, then
checks it reads CLEAN. That check reads every user and takes about half an hour; the exit code says whether it came back CLEAN.
"""
from __future__ import annotations

import argparse
import datetime
import io
import os
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
from verification_reads import status_of  # noqa: E402


def refusal(settings, jobs: list, no_source: bool) -> str:
    """Why this probe may not run now, or ''."""
    import domain_guard
    if jobs:
        return f"{len(jobs)} job(s) of this account are running ({', '.join(str(j.get('job_name')) for j in jobs)}): a write to the source would trip the guard"
    if not no_source:
        why = domain_guard.refuse_reason(settings.source_domain, "Writing to")
        if why:
            return why
    return ""


def verdict(target: dict, source: dict | None) -> str:
    if target.get("copy") == "REFUSED" or target.get("upload") == "REFUSED":
        return "The TARGET side is refusing: the limit (or another) is on the target."
    if source is None:
        return "The target accepts uploads and copies; the source was not probed."
    if source.get("copy") == "REFUSED" and source.get("upload") == "OK":
        return "The limit is on COPIES made on the SOURCE: uploads and the target are open, so a download-and-upload route is not under it."
    if source.get("copy") == "OK":
        return "Nothing is refusing right now: run this at a cap stop, while Google is refusing copies."
    return f"Unclear: target {target}, source {source}."


def pull_verdict(source: dict | None, pull: str | None) -> str:
    """Route 2 of the cloud VM plan: copies made by the target user, of a source file shared to them."""
    if pull is None:
        return ""
    if pull == "OK" and (source or {}).get("copy") == "REFUSED":
        return "PULL WORKS: the target user's copy of a source file was accepted while the source's own copy was refused."
    if pull == "REFUSED":
        return "PULL REFUSED: a copy of a source file is counted against the limit whoever makes it."
    if pull == "OK":
        return "Pull accepted, but the source was not refusing either: run it again at a cap stop."
    return f"Pull unclear: {pull}"


def probe_pull(sd, td, tag: str, size: int, target_user: str) -> str:
    """Upload a test file as the source user, share it (reader, no e-mail) with the target user, copy it as them."""
    from googleapiclient.http import MediaIoBaseUpload
    fid = sd.files().create(body={"name": f"{tag}-source-pull"}, fields="id", media_body=MediaIoBaseUpload(
        io.BytesIO(os.urandom(size)), mimetype="application/octet-stream", resumable=True, chunksize=32 * 2 ** 20)).execute()["id"]
    sd.permissions().create(fileId=fid, sendNotificationEmail=False,
                            body={"type": "user", "role": "reader", "emailAddress": target_user}).execute()
    state, val = _try(lambda: td.files().copy(fileId=fid, body={"name": f"{tag}-target-pull"}, fields="id").execute()["id"])
    print(f"  pull (target copies a shared source file): {state}" + ("" if state == "OK" else f" ({val})"), flush=True)
    return state


def _try(fn) -> tuple[str, str]:
    try:
        return "OK", fn()
    except Exception as exc:      # noqa: BLE001 - a refusal is the answer
        text = str(exc)
        return ("REFUSED" if "userRateLimitExceeded" in text or status_of(exc) == 403 else "ERROR"), text[:160]


def probe_side(label: str, drive, tag: str, size: int) -> dict[str, str]:
    from googleapiclient.http import MediaIoBaseUpload
    data = os.urandom(size)
    out: dict[str, str] = {}
    state, val = _try(lambda: drive.files().create(
        body={"name": f"{tag}-{label}-up"}, fields="id",
        media_body=MediaIoBaseUpload(io.BytesIO(data), mimetype="application/octet-stream", resumable=True, chunksize=32 * 2 ** 20)
    ).execute()["id"])
    out["upload"] = state
    if state == "OK":
        out["copy"], _ = _try(lambda: drive.files().copy(fileId=val, body={"name": f"{tag}-{label}-copy"}, fields="id").execute()["id"])
    print(f"  {label}: " + ", ".join(f"{k} {v}" for k, v in out.items()), flush=True)
    return out


def cleanup(drive, tag: str, label: str) -> int:
    n = 0
    for f in drive.files().list(q=f"name contains '{tag}-{label}'", fields="files(id)", spaces="drive").execute().get("files", []):
        drive.files().delete(fileId=f["id"]).execute()
        n += 1
    return n


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account-id", type=int, required=True)
    ap.add_argument("--no-source", action="store_true", help="probe the target only; write nothing to the source")
    ap.add_argument("--size-mb", type=int, default=200)
    ap.add_argument("--pull", action="store_true", help="also probe a copy made by the target user of a shared source file")
    ap.add_argument("--target-user", help="a target user to probe as (default: the first mapped one)")
    ap.add_argument("--source-user", help="a source user that copied nothing in the last 24 h (default: the first such DONE user)")
    args = ap.parse_args(argv)

    import job_admission
    from auth import AuthManager
    from config import Settings
    from db import MigrationDB
    st = Settings(account_id=args.account_id)
    jobs = [j for j in job_admission.list_active() if j.get("account_id") == args.account_id and job_admission.is_live(j)]
    why = refusal(st, jobs, args.no_source)
    if why:
        print("REFUSED:", why)
        return 2
    auth = AuthManager(st)
    c = sqlite3.connect(f"file:{st.db_path}?mode=ro", uri=True)
    since = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=25)).strftime("%Y-%m-%dT%H")
    busy = {r[0] for r in c.execute("SELECT DISTINCT source_user FROM audit_log WHERE item_type='file' AND timestamp>=?", (since,))}
    done = [r[0] for r in c.execute("SELECT source_email FROM identity_map WHERE entity_type='user' AND status='DONE' ORDER BY source_email")]
    buser = args.target_user or (c.execute("SELECT target_email FROM identity_map WHERE entity_type='user' ORDER BY source_email").fetchone() or [None])[0]
    auser = args.source_user or next((u for u in done if u not in busy), None)
    c.close()
    if not buser or (not args.no_source and not auser):
        print("REFUSED: no user to probe as (need a mapped target user and, for the source, one that copied nothing in 24 h)")
        return 2
    tag = "bitport-limit-probe-" + datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S")
    size = args.size_mb * 2 ** 20
    print(f"probing as {buser} (target)" + ("" if args.no_source else f" and {auser} (source)"), flush=True)
    target = source = pull = None
    td = auth.target_drive(buser)
    sd = None if args.no_source else auth.source_drive(auser, writable=True)
    try:
        target = probe_side("target", td, tag, size)
        source = None if args.no_source else probe_side("source", sd, tag, size)
        if args.pull and sd is not None:
            pull = probe_pull(sd, td, tag, size, buser)
    finally:
        left = cleanup(td, tag, "target") + (0 if sd is None else cleanup(sd, tag, "source"))
        print(f"cleaned up {left} test file(s)", flush=True)
    print(verdict(target, source))
    if pull is not None:
        print(pull_verdict(source, pull))
    if sd is None:
        return 0
    print("re-taking the source-guard baseline and checking it (about half an hour) ...", flush=True)
    import source_guard
    db = MigrationDB(st.db_path)
    try:
        source_guard.snapshot(auth, st, db)
        import json
        client_id = json.load(open(st.source_sa_key, encoding="utf-8")).get("client_id")
        rep = source_guard.check(auth, st, db, client_id)
    finally:
        db.close()
    print(f"source guard after the probe: {rep.get('verdict')} ({rep.get('changeCount', 0)} change(s))")
    return 0 if rep.get("verdict") == "CLEAN" else 3


if __name__ == "__main__":
    raise SystemExit(main())
