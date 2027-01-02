import sys
sys.path.insert(0, "/opt/bitport")
from config import Settings
from auth import AuthManager
s = Settings(account_id=5); a = AuthManager(s)
d = a.directory("source"); users, tok = [], None
while True:
    r = d.users().list(domain=s.source_domain, maxResults=500, pageToken=tok, fields="nextPageToken,users(primaryEmail)").execute()
    users += [u["primaryEmail"] for u in r.get("users", [])]; tok = r.get("nextPageToken")
    if not tok: break
tot = trash = 0; n = 0
for u in users:
    try:
        q = a.source_drive(u).about().get(fields="storageQuota").execute()["storageQuota"]
        tot += int(q.get("usageInDrive") or 0); trash += int(q.get("usageInDriveTrash") or 0); n += 1
    except Exception as e:
        print("skip", u, str(e)[:50])
print("users read", n, "| a. Drive in use now: %.1f GB (trash %.1f GB)" % (tot / 1e9, trash / 1e9))
