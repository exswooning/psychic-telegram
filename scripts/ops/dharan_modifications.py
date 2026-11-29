"""Read-only: the modifications on dharan that are NOT edits. (1) files trashed on dharan whose copy is still live on
new.mdharan.com, with when they were trashed (trashedTime) against when they were copied; (2) sharing on every file
created or edited since SINCE: dharan's grants (mapped to the target domain) against the target's. Writes nothing."""
import sqlite3, sys
from collections import Counter
sys.path.insert(0, "/opt/bitport")
from config import Settings
from auth import AuthManager

SINCE = sys.argv[1]
s = Settings(account_id=7)
assert (s.source_domain, s.target_domain) == ("dharan.gov.np", "new.mdharan.com")
a = AuthManager(s)
db = sqlite3.connect(f"file:{s.db_path}?mode=ro", uri=True)
idmap = {r[0].lower(): r[1].lower() for r in db.execute("select source_email, target_email from identity_map")}


def listing(drv, q, fields):
    out, tok = [], None
    while True:
        r = drv.files().list(q=q, fields=f"nextPageToken,files({fields})", pageSize=1000, pageToken=tok).execute()
        out += r.get("files", [])
        tok = r.get("nextPageToken")
        if not tok:
            return out


def grants(drv, fid):
    ps = drv.permissions().list(fileId=fid, fields="permissions(emailAddress,role,type,domain)", supportsAllDrives=True).execute()
    return {(p.get("type"), (p.get("emailAddress") or p.get("domain") or "anyone").lower(), p["role"]) for p in ps.get("permissions", [])}


trash, by_day, acl = Counter(), Counter(), Counter()
acl_ex = []
for su, tu in db.execute("select source_email, target_email from identity_map where entity_type='user'").fetchall():
    sd, td = a.source_drive(su), a.target_drive(tu)
    for f in listing(sd, "'me' in owners and trashed = true", "id,name,trashedTime,mimeType"):
        row = db.execute("select m.target_id, m.created_at from id_mapping m where m.source_id=? limit 1", (f["id"],)).fetchone()
        if not row:
            trash["trashed, never copied"] += 1; continue
        try:
            t = td.files().get(fileId=row[0], fields="trashed", supportsAllDrives=True).execute()
        except Exception:      # noqa: BLE001
            trash["trashed, target copy gone"] += 1; continue
        if t.get("trashed"):
            trash["trashed on both"] += 1; continue
        when = (f.get("trashedTime") or "")[:10]
        k = "trashed AFTER it was copied (a real change not carried)" if when and when >= row[1][:10] else "trashed BEFORE it was copied"
        trash[k] += 1
        if "AFTER" in k:
            by_day[when] += 1
    for f in listing(sd, f"'me' in owners and trashed = false and (modifiedTime > '{SINCE}' or createdTime > '{SINCE}')", "id,name,mimeType"):
        if f["mimeType"] == "application/vnd.google-apps.folder":
            continue
        row = db.execute("select target_id from id_mapping where source_id=? and type='file' limit 1", (f["id"],)).fetchone()
        if not row:
            continue
        def tr(g):
            typ, who, role = g
            if typ in ("user", "group"):
                loc, _, dom = who.partition("@")
                who = idmap.get(who, f"{loc}@{s.target_domain}" if dom == s.source_domain else who)
            if typ == "domain" and who == s.source_domain:
                who = s.target_domain
            return (typ, who, role)
        sg = {tr(g) for g in grants(sd, f["id"])}
        tg = grants(td, row[0])
        miss, extra = sg - tg, tg - sg
        acl["same sharing" if not miss and not extra else "sharing differs"] += 1
        if miss or extra:
            acl_ex.append((su.split("@")[0], f["name"][:40], sorted(miss)[:3], sorted(extra)[:3]))
print("TRASH:", dict(trash))
print("  trashed after copy, by day:", dict(sorted(by_day.items())))
print("SHARING on files changed since", SINCE, ":", dict(acl))
for r in acl_ex[:12]:
    print("  ", r[0], "|", r[1], "| on dharan only:", r[2], "| on target only:", r[3])
