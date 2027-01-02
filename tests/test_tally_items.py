"""Every item, not only the totals: one missing and one extra still count equal."""
import db as dbm
import tally


def test_each_item_is_matched_missed_or_extra():
    src = {"m1", "m2", "m3", "m4", "skip"}
    tgt = {"t1", "t2", "stray"}
    mapping = {"m1": "t1", "m2": "t2", "m3": "t3"}            # t3 recorded, now gone
    r = tally.compare_ids(src, tgt, mapping, skipped={"skip"})
    assert (r["compared"], r["matched"], r["missingOnTarget"], r["notMigrated"], r["extraOnTarget"]) \
        == (4, 2, 1, 1, 1)
    assert {e["why"] for e in r["examples"]} == {"copied, now missing on the target", "never copied"}


def test_an_event_is_found_by_its_calendar_scoped_key():
    r = tally.compare_ids({"e1"}, {"te1"}, {"me@x::e1": "te1"},
                          key=lambda i: (f"primary::{i}", f"me@x::{i}"))
    assert r["matched"] == 1 and r["notMigrated"] == 0


def _rollup(items, parity=1.0):
    users = [{"source_email": "a@s", "target_email": "a@t", "status": "DONE"}]
    t = {"user": "a@s", "countParity": parity, "services": {}, "items": items}
    return dbm.tally_rollup(users, [t])["users"][0]["verdict"]


def test_equal_counts_with_a_lost_item_is_short_not_complete():
    ok = {"compared": 3, "matched": 3, "notMigrated": 0, "missingOnTarget": 0, "extraOnTarget": 0}
    assert _rollup({"mail": ok, "calendar": ok}) == "COMPLETE"
    assert _rollup({"mail": {**ok, "matched": 2, "notMigrated": 1, "extraOnTarget": 1}}) == "SHORT"
    assert _rollup({"mail": {**ok, "extraOnTarget": 1}}) == "DIFFERS"


def test_unreadable_draft_inventory_cannot_roll_up_as_complete():
    users = [{"source_email": "a@s", "target_email": "a@t", "status": "DONE"}]
    tally_row = {"user": "a@s", "countParity": 1.0,
                 "services": {"mail": {"expected": 3, "target": 3}},
                 "items": {"drafts": {"incomplete": True, "errors": {"source": "403"}}}}
    assert dbm.tally_rollup(users, [tally_row])["users"][0]["verdict"] == "UNKNOWN"


class _Ledger:
    """mapped_ids plus the id_mapping rows carried_in reads parents from."""
    def __init__(self, rows):
        import sqlite3
        self.rows = rows
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("CREATE TABLE id_mapping(source_user, source_id, target_id, type, parent_target_id)")
        self.conn.executemany("INSERT INTO id_mapping VALUES('a@s',?,?,?,?)", rows)
        self.conn.execute("CREATE TABLE audit_log(source_user, item_id, status)")

    def mapped_ids(self, user, types):
        return {sid: tid for sid, tid, kind, _p in self.rows if kind in types}

    def own_shortcuts(self):
        return set()


def test_files_carried_in_from_outside_are_expected_on_the_target():
    """Live, dharan.gov.np pilot: 9 copies of files shared in by Gmail accounts read as
    'more on the target than the source'."""
    assert tally.carried_in(_Ledger([("own1", "t1", "file", "root"), ("outside", "t2", "file", "root"),
                                     ("moved", "moved", "file", "root"), ("outfolder", "t3", "folder", "root")]),
                            "a@s", {"own1": {}}) == {"drive_files": 1, "drive_folders": 1}
    row = {"user": "a@s", "target_user": "a@t", "skipped": {}, "carried": {"drive_files": 1},
           "source": {"counts": {"drive_files": 1}, "errors": {}},
           "target": {"counts": {"drive_files": 2}, "errors": {}}}
    svc = tally.aggregate([row])["services"]["drive_files"]
    assert svc["expected"] == 2 and svc["surplus"] == 0


def test_a_shared_drives_items_mapped_under_its_copier_are_not_expected_in_their_drive():
    # a. -> b., 13 Dec 2026: info@ organizes 10 shared drives; their 200 files read as owed to info@'s own Drive.
    led = _Ledger([("sd", "SD", "shared_drive", None), ("f", "TF", "folder", "SD"), ("x", "TX", "file", "TF"),
                   ("y", "TY", "file", "SD"), ("out", "TO", "file", "root")])
    assert tally.carried_in(led, "a@s", {}) == {"drive_files": 1, "drive_folders": 0}

