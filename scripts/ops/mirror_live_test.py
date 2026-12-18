"""Live Mirror test on the a. -> b. sandbox (account 5, carol@ only; operator GO 29 Nov 2026).
Every kind of change on the source -- new folder, new file, new Doc, edit, rename, move, sharing, trash -- made to
carol@a.'s own test items, then the real `main.py --account-id 5 mirror` cycle, then each change checked on b.
Deletions held (paused) and approved only when they are exactly this test's. Cleans up both sides at the end.
Source writes use the seed key (the sandbox's writer; the source guards stand down for it while the seed runs)."""
import io, json, sqlite3, subprocess, sys, time
sys.path.insert(0, "/opt/bitport")
import mirror_scheduler as ms
from config import Settings
from auth import AuthManager
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

A, B = "carol@a.sarafgloabalexim.com", "carol@b.sarafgloabalexim.com"
ALICE_A, ALICE_B = "alice@a.sarafgloabalexim.com", "alice@b.sarafgloabalexim.com"
s = Settings(account_id=5)
assert (s.source_domain, s.target_domain) == ("a.sarafgloabalexim.com", "b.sarafgloabalexim.com")
auth = AuthManager(s)
src = build("drive", "v3", cache_discovery=False, credentials=service_account.Credentials.from_service_account_file(
    "/opt/bitport/keys/5/seed-sa.json", scopes=["https://www.googleapis.com/auth/drive"], subject=A))
tgt = auth.target_drive(B)
db = sqlite3.connect(f"file:{s.db_path}?mode=ro", uri=True)
results, made = [], []


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def cycle(extra=()):
    log("mirror cycle", *extra)
    p = subprocess.run([".venv/bin/python", "main.py", "--account-id", "5", "mirror", *extra],
                       cwd="/opt/bitport", capture_output=True, text=True, timeout=1800)
    out = [l for l in (p.stdout + p.stderr).splitlines() if l.startswith(("MIRROR", "  !", "  ?"))]
    for l in out:
        log("  ", l[:400])
    return p.returncode


def tid(sid):
    r = db.execute("select target_id from id_mapping where source_user=? and source_id=?", (A, sid)).fetchone()
    return r[0] if r else None


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    log(("PASS " if ok else "FAIL ") + name, detail)


def mk(body, data=None, mime="text/plain"):
    media = MediaIoBaseUpload(io.BytesIO(data), mimetype=mime) if data is not None else None
    f = src.files().create(body=body, media_body=media, fields="id,name").execute()
    made.append(f["id"])
    return f["id"]


root_a = src.files().get(fileId="root", fields="id").execute()["id"]
root_b = tgt.files().get(fileId="root", fields="id").execute()["id"]
try:
    # 0. this mirror follows carol only, deletions held; cycle 0 is the baseline (the migration's copy)
    ms.save_settings(5, enabled=False, interval_min=15, deletion_mode="mirror", cap_pct=2.0, by="claude-mirror-test", users=[A])
    ms.set_paused(5, True)
    cycle()

    # 1. new items on the source
    folder = mk({"name": "MirrorTest folder", "mimeType": "application/vnd.google-apps.folder", "parents": [root_a]})
    fa = mk({"name": "mirror-a.txt", "parents": [folder]}, b"version one\n")
    doc = mk({"name": "Mirror doc", "mimeType": "application/vnd.google-apps.document", "parents": [folder]}, b"hello mirror\n")
    fc = mk({"name": "mirror-c.txt", "parents": [folder]}, b"to be trashed\n")
    time.sleep(20)
    cycle()
    for nm, sid in (("new folder", folder), ("new file", fa), ("new Doc", doc), ("new file 2", fc)):
        t = tid(sid)
        g = tgt.files().get(fileId=t, fields="name,trashed").execute() if t else {}
        check(f"{nm} copied", t and not g.get("trashed"), g.get("name", "not mapped"))

    # 2. modifications on the source
    src.files().update(fileId=fa, media_body=MediaIoBaseUpload(io.BytesIO(b"version two, edited\n"), mimetype="text/plain")).execute()
    src.files().update(fileId=doc, body={"name": "Mirror doc RENAMED"}).execute()
    src.files().update(fileId=fa, addParents=root_a, removeParents=folder, fields="id").execute()
    src.permissions().create(fileId=fa, sendNotificationEmail=False, body={"type": "user", "role": "writer", "emailAddress": ALICE_A}).execute()
    src.files().update(fileId=fc, body={"trashed": True}).execute()
    want_md5 = src.files().get(fileId=fa, fields="md5Checksum").execute()["md5Checksum"]
    time.sleep(20)
    cycle()
    ta = tgt.files().get(fileId=tid(fa), fields="md5Checksum,parents,permissions(emailAddress,role)").execute()
    check("edit carried (content md5)", ta.get("md5Checksum") == want_md5, f"{ta.get('md5Checksum')} vs {want_md5}")
    td = tgt.files().get(fileId=tid(doc), fields="name").execute()
    check("rename carried", td["name"] == "Mirror doc RENAMED", td["name"])
    check("move carried (to My Drive root)", root_b in ta.get("parents", []), str(ta.get("parents")))
    check("sharing carried (alice@b writer)", any((p.get("emailAddress") or "").lower() == ALICE_B and p["role"] == "writer"
                                                  for p in ta.get("permissions", [])), str(ta.get("permissions")))
    tc = tgt.files().get(fileId=tid(fc), fields="trashed").execute()
    check("trash held, not yet applied", not tc.get("trashed"), f"trashed={tc.get('trashed')}")
    rw = sqlite3.connect(f"file:{s.db_path}?mode=ro", uri=True)
    awaiting = rw.execute("select item_id, name from mirror_deletions where status='awaiting'").fetchall()
    check("trash proposed and awaiting a person", (fc, "mirror-c.txt") in [(r[0], r[1]) for r in awaiting], str(awaiting))

    # 3. a person approves -- only when every awaiting deletion is this test's own
    if awaiting and all(r[0] in made for r in awaiting):
        cycle(("--decide", "apply"))
        tc = tgt.files().get(fileId=tid(fc), fields="trashed").execute()
        check("approved trash applied (target bin)", tc.get("trashed"), f"trashed={tc.get('trashed')}")
    else:
        check("approved trash applied (target bin)", False, f"not approved: awaiting holds others {awaiting}")
finally:
    # 4. clean up: this test's items on both sides; the mirror settings back off
    for sid in made:
        t = tid(sid)
        for drv, i in ((src, sid), (tgt, t)):
            if i:
                try:
                    drv.files().delete(fileId=i).execute()
                except Exception as e:      # noqa: BLE001
                    log("cleanup", i, str(e)[:80])
    ms.save_settings(5, enabled=False, interval_min=15, deletion_mode="mirror", cap_pct=2.0, by="claude-mirror-test", users=None)
    ms.set_paused(5, False)
    log("cleaned up", len(made), "test items on a. and b.")
print("\nRESULT", sum(ok for _, ok, _ in results), "of", len(results), "passed")
for n, ok, d in results:
    print(("  PASS " if ok else "  FAIL ") + n, "|", d[:160])
