"""Read-only: bytes that landed in a.'s Drives (every user's own files, created) per hour, 27 Nov 12:00Z -> 29 Nov
14:00Z -- what a. had written when Google first refused (28 Nov ~13:56Z)."""
import sys
from collections import Counter
sys.path.insert(0, "/opt/bitport")
from config import Settings
from auth import AuthManager
s = Settings(account_id=5); a = AuthManager(s)
d = a.directory("source")
users, tok = [], None
while True:
    r = d.users().list(domain=s.source_domain, maxResults=500, pageToken=tok, fields="nextPageToken,users(primaryEmail)").execute()
    users += [u["primaryEmail"] for u in r.get("users", [])]
    tok = r.get("nextPageToken")
    if not tok: break
per_hour, files = Counter(), Counter()
for u in users:
    drv, tok = a.source_drive(u), None
    q = "'me' in owners and createdTime > '2026-11-27T12:00:00' and createdTime < '2026-11-29T14:00:00'"
    while True:
        try:
            r = drv.files().list(q=q, fields="nextPageToken,files(createdTime,size,quotaBytesUsed)", pageSize=1000, pageToken=tok).execute()
        except Exception as e:
            print("skip", u, str(e)[:60]); break
        for f in r.get("files", []):
            b = int(f.get("size") or f.get("quotaBytesUsed") or 0)
            per_hour[f["createdTime"][:13]] += b; files[f["createdTime"][:13]] += 1
        tok = r.get("nextPageToken")
        if not tok: break
print("users", len(users))
run = 0
for h in sorted(per_hour):
    run += per_hour[h]
    print(h, "%7.1f GB" % (per_hour[h] / 1e9), "%6d files" % files[h])
def window(end):
    from datetime import datetime, timedelta
    e = datetime.strptime(end, "%Y-%m-%dT%H"); st = e - timedelta(hours=24)
    return sum(v for h, v in per_hour.items() if st <= datetime.strptime(h, "%Y-%m-%dT%H") < e) / 1e9
print("24 h before 2026-11-28T14: %.1f GB" % window("2026-11-28T14"))
