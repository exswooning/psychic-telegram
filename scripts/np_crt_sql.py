"""Domains under a big suffix (com.np) from crt.sh's public Postgres, which crt.sh's web search can no longer return whole.

crt.sh's search index holds each registrable name reversed ('pn.moc.elpmaxe' for example.com.np), so a prefix query
on it slices a suffix into small pieces; a slice that times out is listed in <out>.dense.
Needs pg8000 (pip install pg8000). Output: one domain a line, ready for np_workspace_leads.py --domains.

    python np_crt_sql.py com.np info.np gov.np -o crt_domains.txt
"""
import argparse, concurrent.futures, os, re, string, sys, threading, time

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
    rows = conn().run("SET statement_timeout = 150000; SELECT identities(certificate)::text FROM certificate"
                      f" WHERE to_tsquery('certwatch', '{rev}:*') @@ identities(certificate)"
                      " AND x509_notAfter(certificate) > now() - interval '1 year'")
    pat = re.compile(r"'(?:[a-z0-9-]+\.)*([a-z0-9-]+\." + re.escape(suffix) + r")'")
    return {m for (s,) in rows for m in pat.findall(s)}


def slice_(suffix, prefix, tries=4):
    """One slice; None when crt.sh times out on it (a dense one: personal names like *shrestha), to retry later."""
    try:
        return names(suffix, prefix)
    except Exception as e:
        local.__dict__.pop("c", None)
        if "timeout" in str(e):
            return None
        if tries > 1:  # crt.sh's pooler full (max_client_conn) or a dropped link
            time.sleep(30)
            return slice_(suffix, prefix, tries - 1)
        print(f"  {suffix} {prefix}: {e}", file=sys.stderr)
        return set()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("suffixes", nargs="+")
    ap.add_argument("-o", default="crt_domains.txt")
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()
    jobs = [(s, x + y) for s in a.suffixes for x in CHARS[:-1] for y in CHARS]
    done_path = a.o + ".slices"  # finished slices, so a re-run resumes
    done = set(open(done_path).read().split()) if os.path.exists(done_path) else set()
    jobs = [j for j in jobs if f"{j[0]}:{j[1]}" not in done]
    lock = threading.Lock()

    def run(j):
        got = slice_(*j)
        with lock, open(a.o, "a") as out, open(done_path, "a") as d:
            if got is None:  # ponytail: dense slices are only listed; split them by hand if they matter
                open(a.o + ".dense", "a").write(f"{j[0]}:{j[1]}\n")
                return
            out.write("".join(x + "\n" for x in sorted(got)))
            d.write(f"{j[0]}:{j[1]}\n")

    with concurrent.futures.ThreadPoolExecutor(a.workers) as ex:
        for i, _ in enumerate(ex.map(run, jobs), 1):
            if i % 20 == 0:
                print(f"{i}/{len(jobs)} slices", flush=True)
    found = sorted(set(open(a.o).read().split()))
    open(a.o, "w").write("\n".join(found) + "\n")
    print(f"done: {len(found)} domains -> {a.o}")


if __name__ == "__main__":
    main()
