"""The migration map reads who is in the move and what waits on whom from the ledger and sign-ins alone."""
import sqlite3

import migration_map
from db import MigrationDB


def test_people_status_moved_counts_and_what_waits_on_whom(tmp_path):
    db = MigrationDB(str(tmp_path / "m.db"))
    tokens = tmp_path / "tok"; tokens.mkdir()
    (tokens / "ann@a.test.json").write_text("{}")
    c = db.conn
    c.execute("INSERT INTO identity_map(source_email,target_email,status) VALUES ('ann@a.test','ann@b.test','DONE')")
    c.execute("INSERT INTO identity_map(source_email,target_email,status,notes) VALUES "
              "('bob@a.test','bob@b.test','FAILED','invalid_grant: Token has been expired or revoked.')")
    c.execute("INSERT INTO colleague_map VALUES ('cy@a.test','cy@b.test')")
    for i in range(3):
        c.execute("INSERT INTO id_mapping(source_user,source_id,target_id,type) VALUES ('ann@a.test',?,?,'file')",
                  (f"s{i}", f"t{i}"))
    c.execute("INSERT INTO id_mapping(source_user,source_id,target_id,type) VALUES ('ann@a.test','0AX','0AY','shared_drive')")
    skip = "SKIPPED_UNMAPPED_IDENTITY"
    for item, ty, st in [("f1:cy@a.test", "acl", skip), ("f2:dee@a.test", "acl", skip),
                         ("cal:dee@a.test", "calendar_acl", skip),
                         ("f3:cy@a.test", "acl", skip), ("f3:cy@a.test", "acl", "SUCCESS")]:   # f3 landed later
        db.log_audit("ann@a.test", item, ty, st, "")
    c.commit()
    m = migration_map.build(sqlite3.connect(str(tmp_path / "m.db")), "a.test", True, str(tokens))
    by = {p["source"]: p for p in m["people"]}
    assert by["ann@a.test"]["status"] == "signed in" and by["ann@a.test"]["moved"] == {"file": 3, "shared_drive": 1}
    assert by["bob@a.test"]["status"] == "sign-in withdrawn"
    assert by["cy@a.test"]["waitingOnThem"] == {"file shares": 1} and by["cy@a.test"]["waitingLands"] == "next run"
    assert by["dee@a.test"]["waitingTotal"] == 2 and by["dee@a.test"]["waitingLands"] == "owed"
    assert m["shared"][0]["via"] == "ann@a.test"
    assert m["summary"]["waitingItems"] == 3 and any("Keep" in x for x in m["cannotMove"])
