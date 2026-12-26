"""Lesson 25: deleting a copied outsider folder whole deleted copies whose source items the listing no longer showed,
but kept their mappings, so the verify read them as missing. Everything under the deleted folder is forgotten now."""
import importlib.util
import os
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location(
    "remove_redundant_outsider_copies", os.path.join(ROOT, "scripts", "ops", "remove_redundant_outsider_copies.py"))
rr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rr)
FOLDER = "application/vnd.google-apps.folder"


class Req:
    def __init__(self, value): self.value = value
    def execute(self): return self.value


class Target:
    """tF (the copied folder) holds tA (listed source item A) and tB (source item B, gone from the listing)."""
    def __init__(self): self.deleted = []
    def files(self): return self
    def list(self, q, **kw):
        kids = {"tF": [{"id": "tA", "mimeType": "x"}, {"id": "tSub", "mimeType": FOLDER}], "tSub": [{"id": "tB", "mimeType": "x"}]}
        return Req({"files": kids.get(q.split("'")[1], [])})
    def get(self, fileId, **kw): return Req({"id": fileId, "ownedByMe": True})
    def delete(self, fileId, **kw):
        self.deleted.append(fileId)
        return Req({})


def test_a_folder_deleted_whole_forgets_every_mapping_inside_it(tmp_path, monkeypatch):
    import outsider_access as oa
    import config, auth, db as dbmod, domain_guard
    d = dbmod.MigrationDB(str(tmp_path / "m.db"))
    d.conn.execute("INSERT INTO identity_map (source_email, target_email, entity_type) VALUES ('u@s.com','u@t.com','user')")
    for s, t, ty in (("F", "tF", "folder"), ("A", "tA", "file"), ("B", "tB", "file"), ("other", "tO", "file")):
        d.conn.execute("INSERT INTO id_mapping (source_user, source_id, target_id, type) VALUES ('u@s.com',?,?,?)", (s, t, ty))
    d.conn.commit()
    tgt = Target()
    items = {"F": {"mimeType": FOLDER}, "A": {"mimeType": "x"}}          # B is no longer in the source listing
    monkeypatch.setattr(config, "Settings", lambda **kw: SimpleNamespace(target_domain="t.com", source_domain="s.com", db_path=""))
    monkeypatch.setattr(auth, "AuthManager", lambda st: SimpleNamespace(source_drive=lambda u: None, target_drive=lambda u: tgt))
    monkeypatch.setattr(dbmod, "MigrationDB", lambda path: d)
    monkeypatch.setattr(domain_guard, "require_not_source", lambda *a: None)
    monkeypatch.setattr(oa, "list_items", lambda src: items)
    monkeypatch.setattr(oa, "tops", lambda items, *a: [{"id": "F"}])
    monkeypatch.setattr(oa, "top_of", lambda items, s: "F")
    monkeypatch.setattr(oa, "redundant_copies", lambda *a: {"F": ["tF", "tA"]})
    d.conn.execute("CREATE TABLE IF NOT EXISTS mail_link_messages (source_user TEXT, message_id TEXT, file_ids TEXT)")
    d.log_audit("u@s.com", "F", "outsider_access", "GRANTED", "")
    assert rr.main(["--account-id", "11", "--apply", "--confirm-domain", "t.com"]) == 0
    assert tgt.deleted == ["tF"]
    left = {s for (s,) in d.conn.execute("SELECT source_id FROM id_mapping WHERE source_user='u@s.com'")}
    assert left == {"other"}          # B's copy went with the folder; its mapping goes too
