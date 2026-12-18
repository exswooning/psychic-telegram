"""
shared_contacts.py -- the domain's shared (external) contacts: the directory every user of the source domain sees in
autocomplete, which per-user contact migration never touches.

Google's Domain Shared Contacts API (still documented, March 2025) is a GData feed:
    https://www.google.com/m8/feeds/contacts/<domain>/full   scope https://www.google.com/m8/feeds, as a domain admin.
Each source entry is re-posted on the target with its contact elements as they are (gd:name, gd:email,
gd:phoneNumber, gd:organization, gd:structuredPostalAddress, content, ...) and only the source's own metadata dropped
(id, updated, edited, links, etag). Idempotent: every copy is recorded in the ledger (id_mapping type
'shared_contact'), and a target entry with the same email addresses is adopted instead of duplicated -- a create whose
reply was lost leaves exactly that. The source is only ever read (the request goes through auth.SourceReadOnlyHttp).
Google says changes can take up to 24 hours to show in autocomplete.

    python shared_contacts.py --account-id 3 --dry-run
    python shared_contacts.py --account-id 3
"""
from __future__ import annotations

import argparse
import json
import logging
import xml.etree.ElementTree as ET

log = logging.getLogger(__name__)

SCOPE = "https://www.google.com/m8/feeds"
FEED = "https://www.google.com/m8/feeds/contacts/{domain}/full"
NS = {"atom": "http://www.w3.org/2005/Atom", "gd": "http://schemas.google.com/g/2005",
      "openSearch": "http://a9.com/-/spec/opensearch/1.1/", "app": "http://www.w3.org/2007/app",
      "gContact": "http://schemas.google.com/contact/2008"}
for _p, _u in NS.items():
    ET.register_namespace("" if _p == "atom" else _p, _u)
SOURCE_ONLY = {f"{{{NS['atom']}}}id", f"{{{NS['atom']}}}updated", f"{{{NS['atom']}}}link",
               f"{{{NS['app']}}}edited", f"{{{NS['atom']}}}author"}
LEDGER_USER = "__shared_contacts__"
HEADERS = {"GData-Version": "3.0"}


def _emails(entry) -> frozenset:
    return frozenset((e.get("address") or "").strip().lower()
                     for e in entry.findall("gd:email", NS) if e.get("address"))


def list_entries(http, domain: str, page: int = 500) -> list:
    """Every entry of the domain's shared contacts feed (Atom), page by page."""
    out, start = [], 1
    while True:
        url = f"{FEED.format(domain=domain)}?max-results={page}&start-index={start}"
        resp, body = http.request(url, "GET", headers=HEADERS)
        if int(resp.status) != 200:
            raise RuntimeError(f"shared contacts of {domain}: HTTP {resp.status}: {body[:200]!r}")
        feed = ET.fromstring(body)
        entries = feed.findall("atom:entry", NS)
        out += entries
        if len(entries) < page:
            return out
        start += page


def target_body(entry) -> bytes:
    """The source entry as a new target entry: its contact elements kept, the source's own metadata dropped."""
    new = ET.Element(f"{{{NS['atom']}}}entry")
    for child in entry:
        if child.tag not in SOURCE_ONLY:
            new.append(child)
    return ET.tostring(new, encoding="utf-8", xml_declaration=True)


def migrate(src_http, tgt_http, db, source_domain: str, target_domain: str, dry_run: bool = False) -> dict:
    stats = {"source": 0, "copied": 0, "adopted": 0, "already": 0, "failed": 0}
    source = list_entries(src_http, source_domain)
    stats["source"] = len(source)
    target = list_entries(tgt_http, target_domain)
    mapped = {r[0] for r in db.conn.execute(
        "SELECT target_id FROM id_mapping WHERE source_user=? AND type='shared_contact'", (LEDGER_USER,))}
    strays = {}
    for t in target:
        tid = t.findtext("atom:id", default="", namespaces=NS)
        if tid not in mapped and _emails(t):
            strays.setdefault(_emails(t), []).append(tid)
    for entry in source:
        sid = entry.findtext("atom:id", default="", namespaces=NS)
        if db.get_target_id(LEDGER_USER, sid, "shared_contact"):
            stats["already"] += 1
            continue
        if dry_run:
            stats["copied"] += 1
            continue
        landed = strays.get(_emails(entry)) if _emails(entry) else None
        if landed:
            tid = landed.pop()
            stats["adopted"] += 1
        else:
            resp, body = tgt_http.request(FEED.format(domain=target_domain), "POST", body=target_body(entry),
                                          headers={**HEADERS, "Content-Type": "application/atom+xml"})
            if int(resp.status) not in (200, 201):
                db.log_audit(LEDGER_USER, sid, "shared_contact", "FAILED", f"HTTP {resp.status}: {body[:200]!r}")
                stats["failed"] += 1
                continue
            tid = ET.fromstring(body).findtext("atom:id", default="", namespaces=NS)
            stats["copied"] += 1
        db.record_mapping(LEDGER_USER, sid, tid, "shared_contact")
        db.log_audit(LEDGER_USER, sid, "shared_contact", "SUCCESS")
    return stats


def _http_for(settings, side: str):
    """A delegated connection as that side's admin; the source one is read-only by construction."""
    import google_auth_httplib2
    from google.oauth2 import service_account

    import auth
    key = settings.source_sa_key if side == "source" else settings.target_sa_key
    admin = settings.source_admin if side == "source" else settings.target_admin
    creds = service_account.Credentials.from_service_account_file(key, scopes=[SCOPE]).with_subject(admin)
    http = google_auth_httplib2.AuthorizedHttp(creds, http=auth._http())
    if side == "source":
        return auth.SourceReadOnlyHttp(http)
    http._bitport_tenant = "target"
    return http


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account-id", type=int, required=True)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    from config import Settings
    from db import MigrationDB
    s = Settings(account_id=a.account_id)
    db = MigrationDB(s.db_path)
    try:
        print(json.dumps(migrate(_http_for(s, "source"), _http_for(s, "target"), db, s.source_domain,
                                 s.target_domain, dry_run=a.dry_run)))
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
