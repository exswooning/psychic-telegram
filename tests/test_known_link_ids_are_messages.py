"""2 Dec 2026, a. -> b.: the Drive pass writes `link_rewrite` rows whose item_id is a Drive FILE id; _known_link_ids returned them with
the message ids and dms_link_rewrite.py died reading one as a Gmail message (HTTP 400 invalidArgument)."""
from types import SimpleNamespace

from db import MigrationDB
from gmail_engine import GmailMigrator


def test_a_drive_file_id_is_not_a_known_link_message(tmp_path):
    db = MigrationDB(str(tmp_path / "l.db"))
    for item, kind, status in (("1950adbd095220cb", "link_rewrite", "SUCCESS"),            # a message the engine rewrote
                               ("18Jx5fjbMqu2CKk2FfvMhy1Vc7uW6hHIdunXlofHRpUc", "link_rewrite", "SUCCESS"),   # a Doc's links
                               ("1950adbd0909d424", "message", "FAILED_SPLIT")):
        db.conn.execute("INSERT INTO audit_log(source_user, item_id, item_type, status, error_message) VALUES (?,?,?,?,?)",
                        ("u@s", item, kind, status, "Unresolved Drive link" if kind == "message" else ""))
    db.conn.commit()
    fake = SimpleNamespace(db=db, source_user="u@s")
    assert GmailMigrator._known_link_ids(fake) == {"1950adbd095220cb", "1950adbd0909d424"}
