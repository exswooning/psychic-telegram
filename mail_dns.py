"""
mail_dns.py -- is a domain's mail DNS right for Google Workspace? Read-only.

What a similar tool's client met after cutover (yipl.com.np, 29 Nov - 4 Dec 2026), each caught here:
  * the MX value typed as "https://smtp.google.com" -- no mail arrived for a morning;
  * three or four old MX records left beside Google's;
  * a 2048-bit DKIM key split wrongly across TXT strings, then regenerated three times, so the
    published key never matched -- "authentication not accepted", mail rejected by Microsoft 365
    recipients (who were also blamed on a blocklist: UCEPROTECT L3 lists Google's whole network,
    nothing a sender can change, so it is not checked);
  * no DMARC record.

Asked of the system resolver through `dig` (on the box and on macOS; no new dependency). A lookup
that could not be made is "unknown", never a pass.

  python mail_dns.py yipl.com.np [more.domains ...]
"""
from __future__ import annotations

import base64
import re
import subprocess
import sys

OK, WARN, STOP, UNKNOWN = "ok", "warn", "stop", "unknown"


def dig(name: str, rtype: str) -> list[str] | None:
    """Records as text, TXT strings joined; None when the lookup itself failed."""
    try:
        p = subprocess.run(["dig", "+short", "+time=5", "+tries=2", rtype, name],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    said = [l.strip() for l in p.stdout.splitlines() if l.strip()]
    lines = [l for l in said if not l.startswith(";;")]
    # dig prints ";; communications error" for one lost packet and then answers: only a remark with no answer is a failure.
    if p.returncode != 0 or (said and not lines):
        return None
    if rtype == "TXT":     # "v=DKIM1; k=rsa; p=MIIB" "IjANBg..." -> one string
        lines = ["".join(re.findall(r'"((?:[^"\\]|\\.)*)"', l)) or l for l in lines]
    return lines


def assess(domain: str, lookup=dig) -> list[dict]:
    out: list[dict] = []
    add = lambda level, title, detail: out.append({"level": level, "title": title, "detail": detail})  # noqa: E731

    mx = lookup(domain, "MX")
    if mx is None:
        add(UNKNOWN, "MX could not be looked up", f"dig MX {domain} failed")
    elif not mx:
        add(STOP, "No MX record", f"{domain} receives no mail. Add one: smtp.google.com, priority 1.")
    else:
        hosts = [r.split()[-1].rstrip(".").lower() for r in mx]
        bad = [h for h in hosts if "/" in h or ":" in h]
        other = [h for h in hosts if h not in bad and not h.endswith(("google.com", "googlemail.com"))]
        if bad:
            add(STOP, "MX value is not a host name", f"{', '.join(bad)}: enter smtp.google.com, no https://")
        elif other:
            add(STOP, "MX records other than Google's", f"{', '.join(other)} still receive part of the mail; "
                f"remove them, keep only smtp.google.com")
        else:
            add(OK, "MX points at Google", ", ".join(hosts))

    txt = lookup(domain, "TXT")
    spf = [t for t in (txt or []) if t.lower().startswith("v=spf1")]
    if txt is None:
        add(UNKNOWN, "SPF could not be looked up", f"dig TXT {domain} failed")
    elif not spf:
        add(STOP, "No SPF record", f'add TXT on {domain}: "v=spf1 include:_spf.google.com ~all"')
    elif len(spf) > 1:
        add(STOP, f"{len(spf)} SPF records", "receivers treat more than one as no SPF at all; merge them into one")
    elif "include:_spf.google.com" not in spf[0].lower():
        add(STOP, "SPF does not include Google", f'{spf[0]} -- add "include:_spf.google.com"')
    elif not re.search(r"[~-]all\s*$", spf[0]):
        add(WARN, "SPF does not end in ~all or -all", spf[0])
    else:
        add(OK, "SPF includes Google", spf[0])

    dk = lookup(f"google._domainkey.{domain}", "TXT")
    keys = [t for t in (dk or []) if "v=dkim1" in t.lower().replace(" ", "")]
    if dk is None:
        add(UNKNOWN, "DKIM could not be looked up", f"dig TXT google._domainkey.{domain} failed")
    elif not keys:
        add(STOP, "No DKIM key published", "Admin console -> Apps -> Gmail -> Authenticate email: generate, "
            "publish at google._domainkey, then Start authentication")
    elif len(keys) > 1:
        add(STOP, f"{len(keys)} DKIM keys at google._domainkey", "keep only the one the Admin console shows now")
    else:
        m = re.search(r"p=([^;]*)", keys[0])
        p = re.sub(r"\s", "", m.group(1)) if m else ""
        try:
            der = base64.b64decode(p, validate=True) if p else b""
        except ValueError:
            der = b""
        if len(der) < 140:      # a 1024-bit key is 162 bytes, 2048-bit 294
            add(STOP, "DKIM key does not decode", "the p= value is cut or has stray characters -- a long key "
                "split into TXT strings by hand is the usual cause; paste it again from the Admin console")
        else:
            add(OK, f"DKIM key published ({'2048' if len(der) > 200 else '1024'}-bit)",
                "it must also be the key the Admin console shows, and authentication STARTED there "
                "-- Google offers no API to read either")

    dm = lookup(f"_dmarc.{domain}", "TXT")
    dmarc = [t for t in (dm or []) if t.lower().startswith("v=dmarc1")]
    if dm is None:
        add(UNKNOWN, "DMARC could not be looked up", f"dig TXT _dmarc.{domain} failed")
    elif not dmarc:
        add(WARN, "No DMARC record", f'Microsoft 365 and large receivers mark or refuse mail without one; add TXT '
            f'_dmarc.{domain}: "v=DMARC1; p=none; rua=mailto:<postmaster address>"')
    else:
        add(OK, "DMARC published", dmarc[0])
    return out


def main(argv: list[str] | None = None) -> int:
    domains = (argv if argv is not None else sys.argv[1:])
    if not domains:
        print(__doc__)
        return 2
    worst = 0
    rank = {OK: 0, WARN: 1, UNKNOWN: 2, STOP: 3}
    for d in domains:
        print(d)
        for i in assess(d):
            print(f"  {i['level']:7} {i['title']}\n          {i['detail']}")
            worst = max(worst, rank[i["level"]])
    return 1 if worst >= rank[STOP] else 0


if __name__ == "__main__":
    sys.exit(main())
