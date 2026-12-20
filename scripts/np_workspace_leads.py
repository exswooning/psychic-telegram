#!/usr/bin/env python3
"""Leads: Nepali companies' domains, who hosts their mail (Google Workspace or not), and who runs their DNS (the likely vendor).

Domains come from certificate transparency (crt.sh, every .np site that ever had an HTTPS cert), from Google Maps
(--maps: businesses in Nepal with a website, any TLD, with name/phone/address; official Places API, needs
GOOGLE_MAPS_API_KEY, billed by Google: ~3 requests per category x city), and/or --domains FILE (one per line, or a CSV
with a header "domain,name,phone,address,category,source", which is how the browser Maps export below is written). Each domain gets three public DNS lookups over DNS-over-HTTPS:
MX (mail provider), NS (DNS host), TXT (SPF). Stdlib only.

Vendor: Google does not publish which reseller sold a subscription; nothing public says so. The DNS host is the best
public proxy -- in Nepal the hosting company that runs a domain's DNS usually sold its Workspace too. Cloudflare /
Google / registrar DNS means "unknown, ask them".

    python3 scripts/np_workspace_leads.py -o leads.csv                    # every .np suffix from crt.sh
    python3 scripts/np_workspace_leads.py --suffixes edu.np -o edu.csv
    python3 scripts/np_workspace_leads.py --no-crt --domains mylist.txt -o leads.csv
    GOOGLE_MAPS_API_KEY=... python3 scripts/np_workspace_leads.py --maps -o leads.csv      # crt.sh + Google Maps
    ... --maps --cities Pokhara,Butwal --categories "hotel,school"                          # narrower (cheaper)
Maps answers are cached in <out>.maps.json, so a re-run does not pay for the same search twice.
Re-running with the same -o resumes: domains already in the file are skipped.
"""
import argparse
import collections
import concurrent.futures
import csv
import html
import json
import os
import re
import ssl
import sys
import time
import urllib.parse
import urllib.request

try:  # python.org's macOS Python ships without root certificates; certifi has them
    import certifi
    CTX = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    CTX = None

SUFFIXES = ["com.np", "org.np", "edu.np", "net.np", "gov.np", "info.np", "mil.np", "coop.np", "name.np"]
DOH = "https://cloudflare-dns.com/dns-query?"
PROVIDERS = [  # (MX host ending, provider)
    ("google.com", "Google Workspace"), ("googlemail.com", "Google Workspace"),
    ("outlook.com", "Microsoft 365"), ("zoho.com", "Zoho"), ("zoho.in", "Zoho"), ("zohomail.com", "Zoho"),
    ("secureserver.net", "GoDaddy"), ("titan.email", "Titan"), ("mailgun.org", "Mailgun"),
]
FIELDS = ["domain", "mail_provider", "likely_vendor", "name", "title", "phone", "emails", "address", "category", "source",
          "mx", "dns_host", "spf"]
# Schools, colleges and universities qualify for Google Workspace for Education (free), so they are not leads; study-abroad
# and admission consultancies are businesses and are, even on .edu/.edu.np or with "university" in the name
# (operator, 18 Dec). Judged on the domain, the Maps name and the site's own title and description.
EDU_DOMAINS = ("ac.np", ".edu")  # .edu.np also holds schools and consultancies: judged by the words alone
EDU_NAME = re.compile(r"college|university|campus|vishwavidyalaya|vidhyapeeth|mahavidyalaya"
                      r"|school|vidh?yalaya|vidh?ya mandir|secondary|boarding|montessori|kindergarten|pre-?school",
                      re.I)  # not "academy": training institutes use it too, and they are businesses
CONSULT = re.compile(r"consult|abroad|overseas|visa\b|ielts|\bpte\b|toefl|immigration|admission (service|partner|agent)"
                     r"|study\s*in\s*(australia|uk|usa|canada|japan|korea|germany|europe|new zealand|ireland|france)",
                     re.I)


def education(domain, text=""):
    text = f"{domain} {text or ''}"
    if CONSULT.search(text):
        return False
    return domain.endswith(EDU_DOMAINS) or bool(EDU_NAME.search(text))


NOVERIFY = ssl._create_unverified_context()  # reading public pages only; small sites' certs are often broken
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
JUNK_EMAIL = re.compile(r"\.(png|jpe?g|gif|svg|webp|css|js)$|@2x|example\.|sentry|wixpress|@(domain|email|yourdomain)\.",
                        re.I)
PHONE = re.compile(r"(?<![\d-])(?:\+?977[-\s]?)?(?:9[78]\d{8}|0\d{1,2}-\d{6,7})(?![\d-])")  # mobiles, and landlines written 01-4xxxxxx
CONTACT_PAGES = ("/contact", "/contact-us", "/contact.html", "/contactus")


def _page(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=6, context=NOVERIFY) as r:
        return r.read(300_000).decode("utf-8", "ignore"), r.geturl()


def _cfemail(hexstr):  # Cloudflare's email obfuscation: the first byte XORs the rest
    k = int(hexstr[:2], 16)
    return "".join(chr(int(hexstr[i:i + 2], 16) ^ k) for i in range(2, len(hexstr), 2))


def _contacts(page):
    page = html.unescape(page)
    cf = re.findall(r'data-cfemail="([0-9a-fA-F]+)"', page) + re.findall(r"email-protection#([0-9a-fA-F]+)", page)
    emails = EMAIL.findall(page) + [_cfemail(h) for h in cf]
    phones = re.findall(r"tel:([+\d][\d\s-]{6,})", page) + PHONE.findall(page)
    return emails, phones


def join_phones(phones, limit=3):
    seen, out = set(), []
    for p in phones:
        p = " ".join(p.split()).strip(" -")
        digits = re.sub(r"\D", "", p).removeprefix("977").lstrip("0")  # +977-1-4229588 == 01-4229588
        if len(digits) >= 7 and digits not in seen:
            seen.add(digits)
            out.append(p)
    return " / ".join(out[:limit])


def site_info(domain):
    """The home page's title and description, and the emails and phone numbers the site publishes (home page, or a
    contact page when the home page shows no email)."""
    for base in (f"https://{domain}", f"http://{domain}"):
        try:
            page, final = _page(base)
        except Exception:
            continue
        t = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
        d = re.search(r"<meta[^>]+name=[\"']description[\"'][^>]+content=[\"']([^\"']*)", page, re.I)
        parts = [html.unescape(m.group(1)).strip() for m in (t, d) if m]
        emails, phones = _contacts(page)
        if not emails:
            for path in CONTACT_PAGES:
                try:
                    e2, p2 = _contacts(_page(urllib.parse.urljoin(final, path))[0])
                except Exception:
                    continue
                emails, phones = emails + e2, phones + p2
                if e2:
                    break
        emails = list(dict.fromkeys(e.lower().strip(".") for e in emails if not JUNK_EMAIL.search(e)))
        emails.sort(key=lambda e: not e.endswith("@" + domain))  # the company's own address first
        return {"title": " -- ".join(" ".join(p.split()) for p in parts if p)[:300], "emails": " / ".join(emails[:3]),
                "phone": join_phones(phones)}
    return {"title": "", "emails": "", "phone": ""}


CITIES = ["Kathmandu", "Lalitpur", "Bhaktapur", "Pokhara", "Biratnagar", "Birgunj", "Butwal", "Bharatpur", "Dharan",
          "Hetauda", "Itahari", "Nepalgunj", "Dhangadhi", "Janakpur", "Bhairahawa", "Damak", "Birtamod", "Tulsipur"]
CATEGORIES = ["company", "office", "software company", "IT company", "bank", "finance company", "insurance company",
              "cooperative", "hospital", "clinic", "hotel", "resort",
              "travel agency", "trekking agency", "consultancy", "education consultancy", "NGO", "law firm",
              "chartered accountant", "manufacturer", "trading company", "distributor", "real estate company",
              "construction company", "engineering consultancy", "media company", "advertising agency"]
# A Maps "website" that is a social page or a site builder is not the company's own domain.
NOT_OWN = ("facebook.com", "instagram.com", "business.site", "linktr.ee", "wa.me", "whatsapp.com", "google.com",
           "youtube.com", "tiktok.com", "blogspot.com", "wixsite.com", "wordpress.com", "linkedin.com", "twitter.com",
           "x.com", "goo.gl", "bit.ly", "site123.me", "weebly.com", "daraz.com.np", "booking.com", "agoda.com",
           "tripadvisor.com", "expedia.com", "hotels.com", "airbnb.com", "makemytrip.com", "trip.com",
           "hostelworld.com", "goibibo.com", "bedsandhotels.com")
NEPAL = {"low": {"latitude": 26.3, "longitude": 80.0}, "high": {"latitude": 30.5, "longitude": 88.3}}


def get(url, tries=4, timeout=30, headers=None, body=None):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "np-leads/1", **(headers or {})},
                                         data=json.dumps(body).encode() if body else None)
            with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
                return r.read()
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(2 ** i)


def registrable(host):
    """www.mail.abc.com.np -> abc.com.np; ns1.host.com -> host.com"""
    parts = host.lower().strip(".").lstrip("*.").split(".")
    n = 3 if len(parts) >= 3 and parts[-1] == "np" else 2
    return ".".join(parts[-n:]) if len(parts) >= n else None


def crt_domains(suffix):
    q = urllib.parse.urlencode({"q": "%." + suffix, "output": "json", "exclude": "expired"})
    rows = json.loads(get("https://crt.sh/?" + q, tries=3, timeout=300))
    return {registrable(n) for r in rows for n in r["name_value"].split()} - {None, suffix}


def maps_places(cities, categories, cache_path):
    """Every Maps business for 'category in city' (20 a page, 3 pages max per search: Google's own limit)."""
    key = os.environ.get("GOOGLE_MAPS_API_KEY") or sys.exit("--maps needs GOOGLE_MAPS_API_KEY (Places API (New) on)")
    cache = json.load(open(cache_path)) if os.path.exists(cache_path) else {}
    hdr = {"Content-Type": "application/json", "X-Goog-Api-Key": key, "X-Goog-FieldMask":
           "places.displayName,places.websiteUri,places.formattedAddress,places.nationalPhoneNumber,"
           "places.primaryTypeDisplayName,nextPageToken"}
    for city in cities:
        for cat in categories:
            q = f"{cat} in {city}, Nepal"
            if q in cache:
                continue
            places, token = [], None
            for _ in range(3):
                body = {"textQuery": q, "pageSize": 20, "regionCode": "NP", "locationRestriction": {"rectangle": NEPAL}}
                if token:
                    body["pageToken"] = token
                r = json.loads(get("https://places.googleapis.com/v1/places:searchText", headers=hdr, body=body))
                places += r.get("places", [])
                token = r.get("nextPageToken")
                if not token:
                    break
            cache[q] = places
            json.dump(cache, open(cache_path, "w"))
            print(f"maps: {q}: {len(places)}", file=sys.stderr)
    info = {}
    for places in cache.values():
        for p in places:
            d = registrable(urllib.parse.urlparse(p.get("websiteUri", "")).hostname or "")
            if d and not d.endswith(NOT_OWN) and d not in info:
                info[d] = {"name": p.get("displayName", {}).get("text", ""), "phone": p.get("nationalPhoneNumber", ""),
                           "address": p.get("formattedAddress", ""),
                           "category": p.get("primaryTypeDisplayName", {}).get("text", ""), "source": "google maps"}
    return info


def dns(name, rtype):
    q = urllib.parse.urlencode({"name": name, "type": rtype})
    ans = json.loads(get(DOH + q, headers={"accept": "application/dns-json"})).get("Answer", [])
    return [a["data"] for a in ans if a.get("type") == {"MX": 15, "NS": 2, "TXT": 16}[rtype]]


def provider(mx_hosts):
    for host in mx_hosts:
        for end, name in PROVIDERS:
            if host.endswith(end):
                return name
    return "Other / self-hosted" if mx_hosts else "No mail (no MX)"


def check(domain):
    mx = sorted({m.split()[-1].rstrip(".").lower() for m in dns(domain, "MX")})
    ns = sorted({n.rstrip(".").lower() for n in dns(domain, "NS")})
    spf = next((t.replace('" "', "").strip('"') for t in dns(domain, "TXT") if "v=spf1" in t), "")
    host = registrable(ns[0]) if ns else ""
    vendor = host
    if host.endswith(("cloudflare.com", "googledomains.com", "google.com", "awsdns", "azure-dns.com")) or "awsdns" in host:
        vendor = "unknown (" + host + ")"
    elif host == domain:
        vendor = "own DNS (ask them)"
    return {"domain": domain, "mail_provider": provider(mx), "mx": " ".join(mx), "dns_host": " ".join(ns),
            "likely_vendor": vendor, "spf": spf,
            # No MX: nobody's mail customer yet (most com.np names are personal sites); skip the slow site read.
            **(site_info(domain) if mx else {"title": "", "emails": "", "phone": ""})}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-o", "--out", default="np_leads.csv")
    ap.add_argument("--suffixes", default=",".join(SUFFIXES))
    ap.add_argument("--domains", help="file with extra domains, one per line")
    ap.add_argument("--no-crt", action="store_true", help="skip crt.sh, use only --domains")
    ap.add_argument("--maps", action="store_true", help="also take businesses' websites from Google Maps")
    ap.add_argument("--cities", default=",".join(CITIES))
    ap.add_argument("--categories", default=",".join(CATEGORIES))
    ap.add_argument("--refresh-sites", action="store_true", help="re-read every lead's site (title, emails, phones)")
    ap.add_argument("--workers", type=int, default=32)
    a = ap.parse_args()

    domains, info = set(), {}
    if a.domains:  # plain list, or a CSV with a header starting "domain," (e.g. a Google Maps export)
        lines = open(a.domains, encoding="utf-8").read().splitlines()
        if lines and lines[0].startswith("domain,"):
            for r in csv.DictReader(lines):
                d = registrable(r["domain"])
                if d and not d.endswith(NOT_OWN):
                    info.setdefault(d, {k: v for k, v in r.items() if k in FIELDS and k != "domain"})
            domains |= set(info)
        else:
            domains |= {registrable(l.split(",")[0].strip().split("//")[-1].split("/")[0])
                        for l in lines if l.strip()} - {None}
    if not a.no_crt:
        for s in a.suffixes.split(","):
            try:
                got = crt_domains(s)
                print(f"crt.sh {s}: {len(got)} domains", file=sys.stderr)
                domains |= got
            except Exception as e:  # crt.sh times out on big sets now and then: re-run later, it resumes
                print(f"crt.sh {s}: failed ({e}); re-run later", file=sys.stderr)

    if a.maps:
        info |= maps_places(a.cities.split(","), a.categories.split(","), a.out + ".maps.json")
        print(f"google maps: {len(info)} businesses with their own website", file=sys.stderr)
        domains |= set(info)

    skipped = a.out.removesuffix(".csv") + ".education.csv"  # schools/colleges/universities: kept for a look, not leads
    for path in (a.out, skipped):  # an older file's columns: rewrite it with today's, so appended rows line up
        if os.path.exists(path):
            rows = list(csv.DictReader(open(path)))
            if rows and list(rows[0]) != FIELDS:
                with open(path, "w", newline="") as f:
                    w = csv.DictWriter(f, FIELDS, extrasaction="ignore", restval="")
                    w.writeheader()
                    w.writerows(rows)
    if a.refresh_sites and os.path.exists(a.out):  # re-read every lead's site: title, emails, phones
        rows = list(csv.DictReader(open(a.out)))
        with concurrent.futures.ThreadPoolExecutor(a.workers) as pool:
            for i, (r, site) in enumerate(zip(rows, pool.map(site_info, [r["domain"] for r in rows])), 1):
                maps_phone = r["phone"] if r.get("source") == "google maps" else ""
                r |= site
                r["phone"] = join_phones([maps_phone, *site["phone"].split(" / ")])
                if i % 500 == 0:
                    print(f"sites {i}/{len(rows)}", file=sys.stderr)
        with open(a.out, "w", newline="") as f:
            w = csv.DictWriter(f, FIELDS, extrasaction="ignore", restval="")
            w.writeheader()
            w.writerows(rows)
    if os.path.exists(a.out):  # re-judge rows an earlier run (or an earlier rule) wrote
        old = list(csv.DictReader(open(a.out)))
        out_ = [r for r in old if education(r["domain"], f'{r.get("name", "")} {r.get("title", "")}')]
        if out_:
            with open(a.out, "w", newline="") as f:
                w = csv.DictWriter(f, FIELDS, extrasaction="ignore")
                w.writeheader()
                w.writerows(r for r in old if r not in out_)
            new = not os.path.exists(skipped)
            with open(skipped, "a", newline="") as f:
                w = csv.DictWriter(f, FIELDS, extrasaction="ignore")
                if new:
                    w.writeheader()
                w.writerows(out_)
            print(f"moved {len(out_)} education rows to {skipped}", file=sys.stderr)
    done = set()
    for path in (a.out, skipped):
        if os.path.exists(path):
            done |= {r["domain"] for r in csv.DictReader(open(path))}
    todo = sorted(domains - done)
    print(f"{len(domains)} domains, {len(done)} already checked, {len(todo)} to check", file=sys.stderr)

    with open(a.out, "a", newline="") as f, open(skipped, "a", newline="") as fx, \
            concurrent.futures.ThreadPoolExecutor(a.workers) as pool:
        w, wx = csv.DictWriter(f, FIELDS), csv.DictWriter(fx, FIELDS)
        for fh, wr in ((f, w), (fx, wx)):
            if fh.tell() == 0:
                wr.writeheader()
        for i, fut in enumerate(concurrent.futures.as_completed({pool.submit(check, d): d for d in todo}), 1):
            try:
                row = {"source": "crt.sh/list", **fut.result()}
                maps = info.get(row["domain"], {})
                site_phone = row["phone"]
                row |= maps
                row["phone"] = join_phones([maps.get("phone", ""), *site_phone.split(" / ")])
                (wx if education(row["domain"], f'{row.get("name", "")} {row["title"]}') else w).writerow(row)
            except Exception as e:
                print(f"skip: {e}", file=sys.stderr)  # not written, so the next run retries it
            if i % 500 == 0:
                f.flush()
                print(f"{i}/{len(todo)}", file=sys.stderr)

    rows = list(csv.DictReader(open(a.out)))
    print("\nMail providers:", collections.Counter(r["mail_provider"] for r in rows).most_common())
    g = [r for r in rows if r["mail_provider"] == "Google Workspace"]
    print(f"\nGoogle Workspace: {len(g)} domains. Top likely vendors (DNS host):")
    for v, n in collections.Counter(r["likely_vendor"] for r in g).most_common(25):
        print(f"  {n:6}  {v}")


if __name__ == "__main__":
    main()
