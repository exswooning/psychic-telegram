"""Adminless shared drives: listed without admin access, read and copied only as people who signed in."""
import json
from types import SimpleNamespace as NS

import shared_drives


def _migrator(tmp_path, seen):
    (tmp_path / "ann@src.example.json").write_text(json.dumps({}))
    settings = NS(max_retries=0, base_backoff=0, max_backoff=0, source_auth="user", user_token_dir=str(tmp_path), shared_drive_workers=1)
    m = shared_drives.SharedDriveMigrator.__new__(shared_drives.SharedDriveMigrator)
    m.settings, m.admin_user = settings, "ann@src.example"
    perms = [{"type": "user", "role": "organizer", "emailAddress": "bob@src.example"},
             {"type": "user", "role": "writer", "emailAddress": "ann@src.example"}]

    def lst(**kw):
        seen.append(kw)
        return NS(execute=lambda: {"permissions": perms} if "fileId" in kw else {"drives": [{"id": "d1", "name": "SD"}]})
    m.__dict__["src"] = NS(drives=lambda: NS(list=lst), permissions=lambda: NS(list=lst))
    m.db = NS(resolve_identity=lambda e: e.replace("src", "tgt"), log_audit=lambda *a: None)
    return m


def test_adminless_lists_and_acts_only_as_people_who_signed_in(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(shared_drives.SharedDriveMigrator, "src", property(lambda self: self.__dict__["src"]))
    m = _migrator(tmp_path, seen)
    assert m.list_source_drives(all_drives=True) == [{"id": "d1", "name": "SD"}]
    assert "useDomainAdminAccess" not in seen[0]
    assert m.reader_for("d1", "SD") == "ann@src.example"            # Bob is the organiser but never signed in
    assert m.copiers_for("d1") == ["ann@src.example"]
    assert all(kw.get("useDomainAdminAccess") is False for kw in seen[1:])


def test_adminless_reads_a_drive_its_person_is_in_only_through_a_group(tmp_path):
    m = _migrator(tmp_path, [])
    assert m.readers([{"type": "group", "role": "writer", "emailAddress": "team@src.example"}]) == ["ann@src.example"]
