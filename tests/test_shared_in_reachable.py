"""Items inside a folder shared in from outside, carried as one shortcut or one grant, are reachable through it -- never
an unmapped source item each (designzgenius, 14 Dec 2026: 52,549 photos)."""
import sqlite3
from types import SimpleNamespace as NS

import verification_coverage as VC


def _v(rows):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE audit_log(source_user, item_id, item_type, status)")
    conn.executemany("INSERT INTO audit_log VALUES('u@s', ?, 'outsider_access', ?)", rows)
    return NS(db=NS(conn=conn), src_user="u@s")


def test_items_under_a_shortcut_or_granted_folder_are_reachable_and_a_copied_folders_are_not():
    files = [{"id": "F", "parents": ["root"]}, {"id": "sub", "parents": ["F"]}, {"id": "p1", "parents": ["sub"]},
             {"id": "G", "parents": ["root"]}, {"id": "p2", "parents": ["G"]},
             {"id": "C", "parents": ["root"]}, {"id": "p3", "parents": ["C"]}, {"id": "loose", "parents": ["root"]}]
    v = _v([("F", "LINK_ACCESS"), ("G", "GRANTED"), ("C", "COPIED")])
    got = VC._reachable_through_shared_folder(v, files, {"F", "sub", "p1", "p2", "p3", "loose"})
    assert got == {"F", "sub", "p1", "p2"}


def test_no_decisions_means_nothing_is_excused():
    assert VC._reachable_through_shared_folder(_v([]), [{"id": "p", "parents": ["F"]}], {"p"}) == set()
