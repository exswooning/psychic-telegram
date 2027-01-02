"""Grants past Google's first page of 100 on a shared-drive item (lesson 160)."""
import copy

from drive_engine import DriveMigrator
from resilience import DailyQuotaGuard
from tests.fakes import _DrivePermissions
from tests.conftest import SRC_USER, TGT_USER


def test_a_grant_on_the_second_page_is_not_removed_by_a_delta(auth, db, settings, identity, monkeypatch):
    src, tgt = auth._get("source", "drive", SRC_USER), auth.target_drive(TGT_USER)
    sid, tid = src.add_binary("a.pdf", data=b"a"), tgt.add_binary("a.pdf", data=b"a")
    people = [{"id": f"p{i}", "type": "user", "role": "reader", "emailAddress": f"u{i}@tenanta.com"} for i in range(150)]
    src.perms[sid] = copy.deepcopy(people)
    tgt.perms[tid] = [dict(p, emailAddress=p["emailAddress"].replace("tenanta", "tenantb")) for p in people]
    for i in range(150):
        with db.write() as c:
            c.execute("INSERT INTO identity_map(source_email, target_email, entity_type, status) VALUES (?,?,'user','DONE')",
                      (f"u{i}@tenanta.com", f"u{i}@tenantb.com"))
        db.log_audit(SRC_USER, f"{sid}:u{i}@tenantb.com", "acl", "SUCCESS", "role=reader")      # Bitport's own to take back

    def paged(self, fileId, fields="", pageToken=None, **_):
        every, start = self.s.perms.get(fileId, []), int(pageToken or 0)
        out = {"permissions": copy.deepcopy(every[start:start + 100])}
        if start + 100 < len(every) and "nextPageToken" in fields:
            out["nextPageToken"] = str(start + 100)
        return out
    monkeypatch.setattr(_DrivePermissions, "_list", paged)
    dm = DriveMigrator(auth, db, settings, SRC_USER, TGT_USER, DailyQuotaGuard(db, TGT_USER, settings.effective_upload_cap()))
    # Google lists the two sides in their own order: the source's last 50 are the target's first.
    tgt.perms[tid].reverse()
    assert dm._follow_shares({"id": sid, "name": "a.pdf"}, tid) == 0
    assert len(tgt.perms[tid]) == 150
