import sqlite3, sys
from collections import Counter
sys.path.insert(0, "/opt/bitport")
from config import Settings
from auth import AuthManager
from verification_reads import status_of
s = Settings(account_id=7); a = AuthManager(s)
db = sqlite3.connect(f"file:{s.db_path}?mode=ro", uri=True); db.row_factory = sqlite3.Row
rows = db.execute("select * from mirror_deletions where status='awaiting'").fetchall()
print("awaiting", len(rows), dict(Counter((r["source_user"].split("@")[0], r["service"], r["item_type"]) for r in rows)))
state = Counter(); ex = {}
drv = {}
for r in rows:
    su = r["source_user"]
    d = drv.setdefault(su, a.source_drive(su) if "@" in su else None)
    try:
        g = d.files().get(fileId=r["item_id"], fields="trashed,explicitlyTrashed,owners(emailAddress)", supportsAllDrives=True).execute()
        k = ("trashed on dharan" if g.get("trashed") else "LIVE on dharan") + f" ({su.split('@')[0]})"
    except Exception as e:      # noqa: BLE001
        k = ("deleted on dharan (404)" if status_of(e) == 404 else "unreadable") + f" ({su.split('@')[0]})"
    state[k] += 1
    ex.setdefault(k, []).append(r["name"])
print(dict(state))
for k, v in ex.items():
    if not k.startswith("trashed on dharan (ward11"):
        print("==", k, v[:10])
print("new copies this cycle:", db.execute("select source_user, item_id, timestamp from audit_log where item_type in ('file','folder') and status='SUCCESS' and timestamp >= '2026-11-29T11:25' ").fetchall())
