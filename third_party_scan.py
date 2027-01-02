"""
third_party_scan.py -- which outside services a tenant is tied to, before and after a move. Read-only.

Two sources, both readable without touching anyone's data:

  * DNS (public): verification records, the senders named in SPF, the mail hosts in MX. These are the
    company-level services (newsletters, help desks, Microsoft/Atlassian/Facebook domain checks). A domain
    move keeps the DNS, so they keep working -- but this is where a sender that is not Google shows up.
  * Google's audit log (Reports API, admin.reports.audit.readonly -- the scope source_guard already holds):
      - `token` authorize events: every app a person allowed "Sign in with Google" / access to their data;
      - `saml` login events: every app that uses GOOGLE as its login (Slack/Zoom/AWS SSO). Google has no API
        that lists those apps, but each sign-in to one is logged with the app's name -- so the ones in use are
        found here. The log keeps 180 days; an app nobody opened in that time is not seen.

Neither kind of connection can be carried across: Google creates no grant without the person, and has no API
that creates a SAML app. What this gives is the list, per person, and -- run again on the target with
--compare -- who has not reconnected yet.

The warning every app gets: most apps find a person by email (unchanged by a move), some by Google's account
id (new tenant = new id, the app sees a stranger). Google does not say which, so every app is listed with the
one fix that works for both: set a password on the app, or make sure its reset email arrives, BEFORE the move.

  python third_party_scan.py --dns designzgenius.com
  python third_party_scan.py --account-id 11 --side source [--days 180]
  python third_party_scan.py --account-id 11 --side target --compare
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys

import mail_dns

# What a record says about a service. Substring of a TXT record / SPF include / MX host -> service name.
TXT_MARKS = {
    "google-site-verification=": "Google (site verification)",
    "ms=ms": "Microsoft 365",
    "atlassian-domain-verification=": "Atlassian (Jira/Confluence)",
    "facebook-domain-verification=": "Facebook / Meta Business",
    "apple-domain-verification=": "Apple",
    "zoom_verify_": "Zoom",
    "slack-domain-verification=": "Slack",
    "docusign=": "DocuSign",
    "adobe-idp-site-verification=": "Adobe",
    "adobe-sign-verification=": "Adobe Sign",
    "stripe-verification=": "Stripe",
    "globalsign-domain-verification=": "GlobalSign (certificates)",
    "dropbox-domain-verification=": "Dropbox",
    "hubspot-developer-verification=": "HubSpot",
    "canva-site-verification=": "Canva",
    "openai-domain-verification=": "OpenAI",
    "anthropic-domain-verification": "Anthropic",
    "notion-domain-verification=": "Notion",
    "miro-verification=": "Miro",
    "figma-domain-verification=": "Figma",
    "cisco-ci-domain-verification=": "Cisco Webex",
    "yandex-verification:": "Yandex",
    "have-i-been-pwned-verification=": "Have I Been Pwned",
}
SPF_MARKS = {
    "_spf.google.com": "Google Workspace", "spf.protection.outlook.com": "Microsoft 365",
    "sendgrid.net": "SendGrid", "servers.mcsv.net": "Mailchimp", "mailgun.org": "Mailgun",
    "amazonses.com": "Amazon SES", "zoho": "Zoho", "_spf.salesforce.com": "Salesforce",
    "mail.zendesk.com": "Zendesk", "mandrillapp.com": "Mailchimp Transactional", "hubspotemail.net": "HubSpot",
    "freshdesk.com": "Freshdesk", "helpscoutemail.com": "Help Scout", "brevo.com": "Brevo",
    "sendinblue.com": "Brevo", "mktomail.com": "Marketo", "secureserver.net": "GoDaddy hosting",
    "websitewelcome.com": "HostGator hosting", "hostinger": "Hostinger", "spf.mailjet.com": "Mailjet",
    "postmarkapp.com": "Postmark", "sparkpostmail.com": "SparkPost", "_spf.mx.cloudflare.net": "Cloudflare Email Routing",
}
MX_MARKS = {
    "google.com": "Google Workspace", "googlemail.com": "Google Workspace", "outlook.com": "Microsoft 365",
    "mimecast": "Mimecast", "pphosted.com": "Proofpoint", "zoho": "Zoho Mail", "barracudanetworks": "Barracuda",
    "secureserver.net": "GoDaddy mail", "mx.cloudflare.net": "Cloudflare Email Routing",
}


def _name_ip(ip: str, lookup) -> str:
    """An SPF ip4: is unnamed; its reverse name usually says whose server it is (designz: GoDaddy, HostGator)."""
    rev = ".".join(reversed(ip.split("/")[0].split("."))) + ".in-addr.arpa"
    names = lookup(rev, "PTR") or []
    host = names[0].rstrip(".").lower() if names else ""
    for mark, svc in SPF_MARKS.items():
        if mark in host:
            return f"{svc} ({host})"
    return host or "unnamed server"


def dns_services(domain: str, lookup=mail_dns.dig) -> list[dict]:
    """[{service, kind, evidence}] -- every outside service the domain's public DNS names."""
    out: list[dict] = []
    seen = set()

    def add(service, kind, evidence):
        if (service, evidence) not in seen:
            seen.add((service, evidence))
            out.append({"service": service, "kind": kind, "evidence": evidence})

    for t in lookup(domain, "TXT") or []:
        low = t.lower()
        if low.startswith("v=spf1"):
            for term in low.split()[1:]:
                term = term.lstrip("+~-?")
                if term.startswith("include:"):
                    inc = term[8:]
                    add(next((s for m, s in SPF_MARKS.items() if m in inc), inc), "sends mail as the domain",
                        f"SPF include:{inc}")
                elif term.startswith("ip4:") or term.startswith("ip6:"):
                    ip = term[4:]
                    add(_name_ip(ip, lookup) if term.startswith("ip4:") else "unnamed server",
                        "sends mail as the domain", f"SPF {term}")
            continue
        for mark, svc in TXT_MARKS.items():
            if low.startswith(mark) or mark in low:
                add(svc, "domain verified with", t[:80])
                break
    for r in lookup(domain, "MX") or []:
        host = r.split()[-1].rstrip(".").lower()
        add(next((s for m, s in MX_MARKS.items() if m in host), host), "receives the domain's mail", f"MX {host}")
    return out


# -- Google's audit log -----------------------------------------------------------------------------------------
def _params(e: dict) -> dict:
    return {q["name"]: q.get("value", q.get("multiValue", q.get("boolValue"))) for q in e.get("parameters", [])}


# Google's own clients, in nearly every log: signing in to the new account is all they need. (infinex, 27 Dec 2026:
# the cutover list told each person to sign back in to Chrome, their phone, Google's import and Bitport itself.)
GOOGLES_OWN = frozenset({
    "77185425430.apps.googleusercontent.com",                                  # Google Chrome
    "1070009224336-sdh77n7uot3oc99ais00jmuft6sk2fg9.apps.googleusercontent.com",  # Android device
    "936475272427.apps.googleusercontent.com",                                 # iOS Account Manager
    "32555940559.apps.googleusercontent.com",                                  # Google Cloud SDK
    "112848987052144057937",                                                   # Data Migration (New)
})


def google_apps(events) -> dict[str, dict]:
    """{app: {kind, client_id, users: {email: last_seen}}} from `token` and `saml` activities.

    `events(app)` yields (activity, event, params) -- source_guard._events' shape, so a fake list tests it."""
    apps: dict[str, dict] = {}
    for app_name, kind, want in (("token", "signed in with Google / allowed access", {"authorize"}),
                                 ("saml", "uses Google as its login (SAML)", {"login_success"})):
        for act, e, p in events(app_name):
            if e.get("name") not in want:
                continue
            if p.get("client_id") in GOOGLES_OWN:
                continue
            name = p.get("app_name") or p.get("application_name") or p.get("client_id") or "unknown app"
            user = ((act.get("actor") or {}).get("email") or "").lower()
            when = (act.get("id") or {}).get("time", "")
            a = apps.setdefault(name, {"kind": kind, "client_id": p.get("client_id") or "", "users": {}})
            if user and when >= a["users"].get(user, ""):
                a["users"][user] = when
    return apps


def by_user(apps: dict[str, dict]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for name, a in apps.items():
        for u in a["users"]:
            out.setdefault(u.split("@")[0], []).append(name)
    return {u: sorted(v, key=str.lower) for u, v in sorted(out.items())}


def not_reconnected(source: dict[str, dict], target: dict[str, dict]) -> dict[str, list[str]]:
    """Per person (local part, so a domain change still pairs them): apps used on the source, not yet on the target."""
    s, t = by_user(source), by_user(target)
    return {u: [a for a in apps if a not in set(t.get(u, []))] for u, apps in s.items()
            if any(a not in set(t.get(u, [])) for a in apps)}


def _client_of(key_path: str) -> str:
    try:
        with open(key_path, encoding="utf-8") as fh:
            return json.load(fh).get("client_id") or "-"
    except (OSError, ValueError):
        return "-"


def _reports_events(settings, side: str, days: int):
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    import source_guard
    import verify_scopes
    key, admin = getattr(settings, f"{side}_sa_key"), getattr(settings, f"{side}_admin")
    creds = service_account.Credentials.from_service_account_file(
        key, scopes=[verify_scopes.SOURCE_AUDIT_SCOPE], subject=admin)
    svc = build("admin", "reports_v1", credentials=creds, cache_discovery=False)
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Bitport's own service accounts sign in as each person too: not an app anyone reconnects.
    own = {_client_of(getattr(settings, f"{s}_sa_key", "")) for s in ("source", "target")}
    return lambda app: [(a, e, p) for a, e, p in source_guard._events(svc, app, since) if p.get("client_id") not in own]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dns", nargs="*", default=None, help="domains to read DNS for (default: the side's domain)")
    ap.add_argument("--account-id", type=int)
    ap.add_argument("--side", choices=["source", "target"], default="source")
    ap.add_argument("--days", type=int, default=180, help="audit log window (Google keeps 180 days)")
    ap.add_argument("--compare", action="store_true", help="on --side target: who has not reconnected yet")
    a = ap.parse_args(argv)

    report: dict = {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "side": a.side}
    settings = None
    if a.account_id is not None or a.dns is None:      # no flags: the dashboard's account, from its environment
        from config import Settings
        settings = Settings(account_id=a.account_id) if a.account_id is not None else Settings()
    domains = a.dns or ([getattr(settings, f"{a.side}_domain")] if settings else [])
    for d in domains:
        found = dns_services(d)
        report.setdefault("dns", {})[d] = found
        print(f"{d}: {len(found)} outside service(s) named in DNS")
        for f in found:
            print(f"  {f['service']:38} {f['kind']:28} {f['evidence']}")
        for i in mail_dns.assess(d):
            if i["level"] != mail_dns.OK:
                print(f"  mail {i['level']:7} {i['title']}: {i['detail']}")

    if settings is None:
        return 0
    try:
        apps = google_apps(_reports_events(settings, a.side, a.days))
    except Exception as exc:  # noqa: BLE001 -- the DNS half above still stands
        print(f"audit log not readable on the {a.side} ({str(exc)[:160]}); the app list needs "
              "admin.reports.audit.readonly in that side's delegation")
        return 2
    report["apps"] = {n: {**v, "users": sorted(v["users"])} for n, v in apps.items()}
    print(f"\n{len(apps)} app(s) people connected with Google on the {a.side} (last {a.days} days):")
    for n, v in sorted(apps.items(), key=lambda kv: -len(kv[1]["users"])):
        print(f"  {len(v['users']):4} people  {n}  [{v['kind']}]")
    print("\nEvery app: set a password on it (or make sure its reset email arrives) BEFORE the move -- an app that "
          "knows people by Google's account id sees a stranger after it, and Google does not say which apps do.")

    out_dir = os.path.join("logs", "reports", str(a.account_id if a.account_id is not None
                                                  else getattr(settings, "account_id", None) or "default"))
    os.makedirs(out_dir, exist_ok=True)
    if a.compare and a.side == "target":
        src_path = os.path.join(out_dir, "third-party-source.json")
        try:
            src = json.load(open(src_path))["apps"]
        except (OSError, KeyError, ValueError):
            print(f"no source scan at {src_path}: run --side source first")
            return 2
        src = {n: {**v, "users": {u: "" for u in v["users"]}} for n, v in src.items()}
        missing = not_reconnected(src, apps)
        report["not_reconnected"] = missing
        print(f"\n{len(missing)} person(s) have not reconnected every app yet:")
        for u, lst in missing.items():
            print(f"  {u}: {', '.join(lst)}")
    with open(os.path.join(out_dir, f"third-party-{a.side}.json"), "w") as f:
        json.dump(report, f, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
