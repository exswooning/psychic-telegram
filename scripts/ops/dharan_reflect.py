"""Read-only: does new.mdharan.com reflect what changed on dharan? Every owned Drive item of every user, both sides.
Reports per kind: new on the source and not copied, renamed, moved, edited (content newer than the copy), deleted
on the source but still on the target. Reads dharan through the read-only client; writes nothing."""
import sqlite3, sys
from collections import Counter, defaultdict
sys.path.insert(0, "/opt/bitport")
from config import Settings
from auth import AuthManager

s = Settings(account_id=7)
assert (s.source_domain, s.target_domain) == ("dharan.gov.np", "new.mdharan.com")
a = AuthManager(s)
db = sqlite3.connect(f"file:{s.db_path}?mode=ro", uri=True)
F = "nextPageToken,files(id,name,parents,modifiedTime,mimeType,trashed)"


def listing(drv, q):
    out, tok = {}, None
    while True:
        r = drv.files().list(q=q, fields=F, pageSize=1000, pageToken=tok).execute()
        out.update({f["id"]: f for f in r.get("files", [])})
        tok = r.get("nextPageToken")
        if not tok:
            return out


kinds, ex = Counter(), defaultdict(list)
for su, tu in db.execute("select source_email, target_email from identity_map where entity_type='user'").fetchall():
    src = listing(a.source_drive(su), "'me' in owners and trashed = false")
    tgt = listing(a.target_drive(tu), "trashed = false")
    m = dict(db.execute("select source_id, target_id from id_mapping where source_user=? and type in ('file','folder')", (su,)).fetchall())
    carried = dict(db.execute("select item_id, modified_time from audit_log where source_user=? and item_type='file' and status='SUCCESS'", (su,)).fetchall())
    decided = {r[0]: r[1] for r in db.execute("select item_id, status from audit_log where source_user=? and item_type in ('file','folder')", (su,))}
    for sid, f in src.items():
        tid = m.get(sid)
        if not tid:
            k = "new, not copied" if sid not in decided else f"not copied: {decided[sid]}"
            kinds[k] += 1; ex[k].append((su, f["name"], f["modifiedTime"])); continue
        t = tgt.get(tid)
        if not t:
            kinds["copied, target missing"] += 1; ex["copied, target missing"].append((su, f["name"])); continue
        kinds["mapped"] += 1
        if f["name"] != t["name"]:
            kinds["renamed on source, not on target"] += 1; ex["renamed on source, not on target"].append((su, f["name"], t["name"]))
        sp = [m.get(p, p) for p in f.get("parents", [])]
        if f.get("parents") and set(sp) != set(t.get("parents", [])) and any(p in m for p in f["parents"]):
            kinds["moved on source, not on target"] += 1; ex["moved on source, not on target"].append((su, f["name"]))
        if f["mimeType"] != "application/vnd.google-apps.folder" and carried.get(sid) and f["modifiedTime"] > carried[sid]:
            kinds["edited after its last copy"] += 1; ex["edited after its last copy"].append((su, f["name"], f["modifiedTime"], carried[sid]))
    for sid, tid in m.items():
        if sid not in src and tid in tgt and sid != tid:
            kinds["gone from source (deleted/trashed/given away), still on target"] += 1
            ex["gone from source (deleted/trashed/given away), still on target"].append((su, tgt[tid]["name"]))
print(dict(kinds))
for k, v in ex.items():
    print(f"== {k} ({len(v)})")
    for r in v[:8]:
        print("  ", *r)
