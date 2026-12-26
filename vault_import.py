"""
vault_import.py -- mail held in the source's Google Vault (archived, suspended or departed staff), into the target.

Steps: a Vault matter and an MBOX export of the named accounts (vault.googleapis.com, scope ediscovery) -> wait for it
-> download its files from Cloud Storage as the source admin (devstorage.read_only) -> every message imported into the
target mailbox with messages.import (its own Date kept, labelled "Vault import"). Idempotent by Message-ID: a message
the target already holds (rfc822msgid) is adopted, never imported twice; each one is recorded (id_mapping type
'vault_message').

Creating a matter and an export WRITES to the source tenant (an audit-visible Vault matter; no user data changes), so
it needs --confirm-matter <source domain> typed out, and a government source is refused outright. Vault is not in
Business Starter (Google's Vault FAQ: Business Plus, Enterprise, Education, Frontline); on such a tenant Google answers
403 and this says so.

    python vault_import.py --account-id N --accounts a@src,b@src --map a@src=a@tgt,b@src=b@tgt --dry-run
    python vault_import.py --account-id N --accounts ... --map ... --confirm-matter src.example.org
"""
from __future__ import annotations

import argparse
import email
import hashlib
import io
import json
import mailbox
import os
import tempfile
import time
import zipfile

VAULT_SCOPE = "https://www.googleapis.com/auth/ediscovery"
STORAGE_SCOPE = "https://www.googleapis.com/auth/devstorage.read_only"
LABEL = "Vault import"
POLL_SEC = 30


def refuse(source_domain: str, confirm: str | None) -> str | None:
    """Why a matter may not be made on this source, or None."""
    import domain_guard
    if domain_guard.is_government(source_domain):
        return f"{source_domain} is a government domain: Bitport never creates anything on it (a Vault matter included)"
    if (confirm or "").strip().lower() != source_domain.lower():
        return f"a Vault matter is a write on {source_domain}: pass --confirm-matter {source_domain} to allow it"
    return None


def export_mail(vault, accounts: list[str], name: str, sleep=time.sleep) -> list[dict]:
    """A matter and an MBOX export of these accounts' mail; returns the export's Cloud Storage files when done."""
    matter = vault.matters().create(body={"name": name, "description": "Bitport migration (read-out of mail)"}).execute()
    mid = matter["matterId"]
    export = vault.matters().exports().create(matterId=mid, body={
        "name": name,
        "query": {"corpus": "MAIL", "dataScope": "ALL_DATA", "searchMethod": "ACCOUNT",
                  "accountInfo": {"emails": accounts}},
        "exportOptions": {"mailOptions": {"exportFormat": "MBOX"}},
    }).execute()
    while True:
        got = vault.matters().exports().get(matterId=mid, exportId=export["id"]).execute()
        status = got.get("status")
        if status == "COMPLETED":
            return (got.get("cloudStorageSink") or {}).get("files") or []
        if status == "FAILED":
            raise RuntimeError(f"Vault export {export['id']} failed: {json.dumps(got.get('stats') or {})[:200]}")
        sleep(POLL_SEC)


def iter_messages(blob: bytes):
    """Raw RFC 822 messages from an export file: an mbox, or a zip of mbox files."""
    def from_mbox(data: bytes):
        with tempfile.NamedTemporaryFile(suffix=".mbox", delete=False) as fh:
            fh.write(data)
            path = fh.name
        try:
            for msg in mailbox.mbox(path):
                yield msg.as_bytes()
        finally:
            os.unlink(path)
    if zipfile.is_zipfile(io.BytesIO(blob)):
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            for n in z.namelist():
                if n.lower().endswith(".mbox"):
                    yield from from_mbox(z.read(n))
    else:
        yield from from_mbox(blob)


def owner_of(raw: bytes, accounts: list[str]) -> str | None:
    """The Vault account this message belongs to (exports name the account in X-Gm headers or recipients)."""
    msg = email.message_from_bytes(raw)
    hay = " ".join(str(msg.get(h, "")) for h in ("Delivered-To", "To", "Cc", "From", "X-Gm-Original-To")).lower()
    hits = [a for a in accounts if a.lower() in hay]
    return hits[0] if len(hits) == 1 else None


def import_messages(gmail_for, db, raws, mapping: dict, accounts: list[str], dry_run=False) -> dict:
    import base64
    stats = {"imported": 0, "adopted": 0, "already": 0, "unowned": 0, "failed": 0}
    labels = {}
    for raw in raws:
        msg = email.message_from_bytes(raw)
        mid = (msg.get("Message-ID") or "").strip()
        key = mid or "sha256:" + hashlib.sha256(raw).hexdigest()
        owner = owner_of(raw, accounts) if len(accounts) > 1 else accounts[0]
        if not owner or owner not in mapping:
            stats["unowned"] += 1
            continue
        if db.get_target_id(owner, key, "vault_message"):
            stats["already"] += 1
            continue
        if dry_run:
            stats["imported"] += 1
            continue
        target = mapping[owner]
        g = gmail_for(target)
        try:
            found = g.users().messages().list(userId="me", q=f"rfc822msgid:{mid.strip('<>')}", maxResults=1,
                                              includeSpamTrash=True).execute().get("messages") if mid else None
            if found:
                tid = found[0]["id"]
                stats["adopted"] += 1
            else:
                if target not in labels:
                    have = {l["name"]: l["id"] for l in g.users().labels().list(userId="me").execute().get("labels", [])}
                    labels[target] = have.get(LABEL) or g.users().labels().create(
                        userId="me", body={"name": LABEL}).execute()["id"]
                tid = g.users().messages().import_(userId="me", internalDateSource="dateHeader", body={
                    "raw": base64.urlsafe_b64encode(raw).decode(), "labelIds": [labels[target]]}).execute()["id"]
                stats["imported"] += 1
            db.record_mapping(owner, key, tid, "vault_message")
        except Exception as exc:      # noqa: BLE001
            db.log_audit(owner, key, "vault_message", "FAILED", str(exc)[:300])
            stats["failed"] += 1
    return stats


def _clients(settings, confirm_ok: bool):
    import google_auth_httplib2
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    import auth
    creds = service_account.Credentials.from_service_account_file(
        settings.source_sa_key, scopes=[VAULT_SCOPE, STORAGE_SCOPE]).with_subject(settings.source_admin)
    http = google_auth_httplib2.AuthorizedHttp(creds, http=auth._http())
    if confirm_ok:
        http._bitport_source_writes_ok = True      # the matter and export only; refuse() passed above
    return build("vault", "v1", http=http, cache_discovery=False), http


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account-id", type=int, required=True)
    ap.add_argument("--accounts", required=True, help="source accounts whose Vault mail is read, comma-separated")
    ap.add_argument("--map", required=True, help="src=tgt pairs, comma-separated")
    ap.add_argument("--confirm-matter")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    from config import Settings
    from db import MigrationDB
    import auth as A
    s = Settings(account_id=a.account_id)
    accounts = [x.strip() for x in a.accounts.split(",") if x.strip()]
    mapping = dict(p.split("=", 1) for p in a.map.split(",") if "=" in p)
    why = refuse(s.source_domain, a.confirm_matter)
    if why:
        raise SystemExit(f"REFUSED: {why}")
    if a.dry_run:
        print(json.dumps({"would_export": accounts, "into": mapping}))
        return 0
    vault, http = _clients(s, confirm_ok=True)
    files = export_mail(vault, accounts, f"Bitport migration {time.strftime('%Y-%m-%d %H:%M')}")
    am = A.AuthManager(s)
    db = MigrationDB(s.db_path)
    total = {}
    try:
        for f in files:
            url = (f"https://storage.googleapis.com/storage/v1/b/{f['bucketName']}/o/"
                   f"{__import__('urllib.parse').parse.quote(f['objectName'], safe='')}?alt=media")
            resp, blob = http.request(url, "GET")
            if int(resp.status) != 200:
                raise SystemExit(f"download of {f['objectName']} failed: HTTP {resp.status}")
            stats = import_messages(lambda u: am.target_gmail(u), db, iter_messages(blob), mapping, accounts)
            for k, v in stats.items():
                total[k] = total.get(k, 0) + v
    finally:
        db.close()
    print(json.dumps(total))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
