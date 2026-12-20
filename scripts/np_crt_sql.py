"""Domains under a big suffix (com.np) from crt.sh's public Postgres, which crt.sh's web search can no longer return whole.

crt.sh's search index holds each registrable name reversed ('pn.moc.elpmaxe' for example.com.np), so a prefix query
on it slices a suffix into small pieces; a slice that times out is split one character deeper.
Needs pg8000 (pip install pg8000). Output: one domain a line, ready for np_workspace_leads.py --domains.

    python np_crt_sql.py com.np info.np gov.np -o crt_domains.txt
"""
import argparse, concurrent.futures, re, string, sys, threading, time

import pg8000.native as pg

CHARS = string.ascii_lowercase + string.digits + "-"
local = threading.local()


def conn():
    if not hasattr(local, "c"):
        local.c = pg.Connection("guest", host="crt.sh", port=5432, database="certwatch", timeout=300)
    return local.c


def names(suffix, prefix):
    """Registrable domains under suffix whose reversed label starts with prefix, from certs valid in the last year."""
    rev = suffix[::-1] + "." + prefix
    assert re.fullmatch(r"[a-z0-9.-]+", rev)  # inlined: crt.sh's pooler drops prepared statements
    rows = conn().run("SET statement_timeout = 240000; SELECT identities(certificate)::text FROM certificate"
                      f" WHERE to_tsquery('certwatch', '{rev}:*') @@ identities(certificate)"
                      " AND x509_notAfter(certificate) > now() - interval '1 year'")
    pat = re.compile(r"'(?:[a-z0-9-]+\.)*([a-z0-9-]+\." + re.escape(suffix) + r")'")
    return {m for (s,) in rows for m in pat.findall(s)}


def slice_(suffix, prefix, tries=4):
    try:
        return names(suffix, prefix)
    except Exception as e:
        local.__dict__.pop("c", None)
        if "timeout" not in str(e) and tries > 1:  # crt.sh's pooler full (max_client_conn) or a dropped link
            time.sleep(30)
            return slice_(suffix, prefix, tries - 1)
        if "timeout" not in str(e) or len(prefix) >= 4:
            print(f"  {suffix} {prefix}: {e}", file=sys.stderr)
            return set()
        out = set()
        for ch in CHARS:
            out |= slice_(suffix, prefix + ch)
        return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("suffixes", nargs="+")
    ap.add_argument("-o", default="crt_domains.txt")
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()
    jobs = [(s, x + y) for s in a.suffixes for x in CHARS[:-1] for y in CHARS]
    found = set()
    with concurrent.futures.ThreadPoolExecutor(a.workers) as ex:
        for i, got in enumerate(ex.map(lambda j: slice_(*j), jobs), 1):
            found |= got
            if i % 20 == 0:
                print(f"{i}/{len(jobs)} slices, {len(found)} domains", flush=True)
                open(a.o, "w").write("\n".join(sorted(found)) + "\n")
    open(a.o, "w").write("\n".join(sorted(found)) + "\n")
    print(f"done: {len(found)} domains -> {a.o}")


if __name__ == "__main__":
    main()
