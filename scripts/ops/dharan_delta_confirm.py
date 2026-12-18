"""Read-only manual confirmation: every dharan Drive file created or modified in the window, side by side with its
new.mdharan.com copy -- name, parent folder (mapped), modified time, md5 for binaries, and for Docs/Sheets/Slides the
hash of an export of each side (content, not metadata). Writes nothing."""
import hashlib, sqlite3, sys
sys.path.insert(0, "/opt/bitport")
from config import Settings
from auth import AuthManager

SINCE = sys.argv[1]
s = Settings(account_id=7)
assert (s.source_domain, s.target_domain) == ("dharan.gov.np", "new.mdharan.com")
a = AuthManager(s)
db = sqlite3.connect(f"file:{s.db_path}?mode=ro", uri=True)
F = "id,name,mimeType,size,md5Checksum,modifiedTime,createdTime,parents"
EXP = {"application/vnd.google-apps.document": "text/plain",
       "application/vnd.google-apps.spreadsheet": "text/csv",
       "application/vnd.google-apps.presentation": "text/plain"}
tot = {"files": 0, "identical": 0}
for su, tu in db.execute("select source_email, target_email from identity_map where entity_type='user'").fetchall():
    sd, td = a.source_drive(su), a.target_drive(tu)
    q = f"'me' in owners and trashed = false and (modifiedTime > '{SINCE}' or createdTime > '{SINCE}')"
    for f in sd.files().list(q=q, fields=f"files({F})", pageSize=1000).execute().get("files", []):
        if f["mimeType"] == "application/vnd.google-apps.folder":
            continue
        tot["files"] += 1
        row = db.execute("select target_id from id_mapping where source_id=? and type='file' order by source_user=? desc limit 1",
                         (f["id"], su)).fetchone()
        print(f"\n[{su.split('@')[0]}] {f['name']}  ({f['mimeType'].split('.')[-1].split('/')[-1]})")
        print(f"   source: created {f['createdTime'][:19]}  modified {f['modifiedTime'][:19]}  md5 {f.get('md5Checksum', '-')[:10]}")
        if not row:
            st = db.execute("select status from audit_log where item_id=? limit 1", (f["id"],)).fetchone()
            print(f"   target: NOT COPIED  (ledger: {st[0] if st else 'no row'})")
            continue
        t = td.files().get(fileId=row[0], fields=F, supportsAllDrives=True).execute()
        print(f"   target: created {t['createdTime'][:19]}  modified {t['modifiedTime'][:19]}  md5 {t.get('md5Checksum', '-')[:10]}")
        checks = {"name": f["name"] == t["name"], "modified": f["modifiedTime"][:19] == t["modifiedTime"][:19]}
        sp = {(db.execute("select target_id from id_mapping where source_id=? limit 1", (p,)).fetchone() or [p])[0] for p in f.get("parents", [])}
        checks["folder"] = bool(sp & set(t.get("parents", []))) or not f.get("parents")
        if f.get("md5Checksum"):
            checks["content(md5)"] = f["md5Checksum"] == t.get("md5Checksum")
        elif f["mimeType"] in EXP:
            hs = hashlib.sha1(sd.files().export(fileId=f["id"], mimeType=EXP[f["mimeType"]]).execute()).hexdigest()
            ht = hashlib.sha1(td.files().export(fileId=row[0], mimeType=EXP[f["mimeType"]]).execute()).hexdigest()
            checks["content(export)"] = hs == ht
        ok = all(checks.values())
        tot["identical"] += ok
        print("   " + "  ".join(f"{k} {'OK' if v else 'DIFFERS'}" for k, v in checks.items()) + ("   => IDENTICAL" if ok else "   => NOT AT PARITY"))
print("\nTOTAL", tot)
