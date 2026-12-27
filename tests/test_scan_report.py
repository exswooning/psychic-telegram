"""The free pre-migration scan report: built from recorded discovery rows only, newest scan per user."""
import json
import sqlite3

import scan_report as R


def _conn():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE discovery (source_user TEXT, scanned_at TEXT, file_count INT, folder_count INT, "
              "native_count INT, shortcut_count INT, max_depth INT, total_bytes INT, largest_bytes INT, "
              "oversized_native INT, messages_total INT, threads_total INT, user_label_count INT, est_days REAL, "
              "mime_histogram TEXT)")
    rows = [
        ("a@x", "2026-11-01T00:00:00Z", 1, 1, 0, 0, 1, 10, 10, 0, 1, 1, 0, 0.1, json.dumps({"application/pdf": 1})),
        ("a@x", "2026-11-02T00:00:00Z", 5, 2, 1, 0, 3, 5_000_000_000, 2_000_000_000, 1, 100, 80, 2, 0.5,
         json.dumps({"application/pdf": 3, "application/vnd.google-apps.site": 1})),
        ("b@x", "2026-11-02T00:00:00Z", 2, 1, 1, 1, 2, 1_000, 900, 0, 7, 7, 0, 0.2,
         json.dumps({"application/vnd.google-apps.form": 1})),
    ]
    c.executemany("INSERT INTO discovery VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    return c


def test_only_the_newest_scan_per_user_counts_and_hand_work_is_named():
    s = R.summarise(R.latest_scans(_conn()))
    assert s["users"] == 2 and s["files"] == 8 and s["messages"] == 107 and s["maxDepth"] == 3
    assert s["handWork"]["Google Sites"] == {"count": 1, "why": R.HAND_WORK["application/vnd.google-apps.site"][1],
                                             "users": ["a@x"]}
    assert s["handWork"]["Google Forms"]["users"] == ["b@x"] and s["largestOwner"] == "a@x"


def test_the_page_escapes_names_and_says_nothing_was_changed():
    s = R.summarise(R.latest_scans(_conn()))
    s["topUsers"][0]["user"] = "<script>x</script>"
    page = R.render_html(s, "src.test", "tgt.test")
    assert "<script>x" not in page and "&lt;script&gt;" in page and "Nothing was changed" in page


def test_a_rare_type_only_a_person_can_move_is_never_cut_from_the_histogram():
    from collections import Counter
    import discovery
    mimes = Counter({f"type/{i}": 100 for i in range(60)})
    mimes["application/vnd.google-apps.site"] = 1
    h = discovery._histogram(mimes)
    assert h["application/vnd.google-apps.site"] == 1 and len(h) == 41


def test_shared_drives_are_counted_and_an_unreadable_one_is_named_not_zeroed():
    import sqlite3
    import discovery

    class Ex:
        def __init__(self, v): self.v = v
        def execute(self): return self.v

    class Admin:
        def drives(self):
            class D:
                def list(self, **k): return Ex({"drives": [{"id": "d1", "name": "Finance"}, {"id": "d2", "name": "Ext"}]})
            return D()
        def permissions(self):
            class P:
                def list(self, fileId, **k):
                    return Ex({"permissions": [{"type": "user", "role": "organizer", "emailAddress":
                                                "boss@src.test" if fileId == "d1" else "x@other.test"}]})
            return P()

    class Member:
        def files(self):
            class F:
                def list(self, **k): return Ex({"files": [{"mimeType": "application/pdf", "size": "1000"},
                                                          {"mimeType": "application/vnd.google-apps.folder"}]})
            return F()

    conn = sqlite3.connect(":memory:")
    rows = discovery.scan_shared_drives(Admin(), lambda e: Member(), conn, "src.test")
    assert rows[0]["file_count"] == 1 and rows[0]["folder_count"] == 1 and rows[0]["read_as"] == "boss@src.test"
    assert rows[1]["error"] and "no member of this domain" in rows[1]["error"]
    s = R.summarise(R.latest_scans(_conn()), R.shared_drives(conn))
    assert s["sharedDriveFiles"] == 1 and s["files"] == 9 and len(s["sharedDrives"]) == 2
    assert "Finance" in R.render_html(s, "src.test", "tgt.test")


def test_the_report_carries_the_measured_estimate_or_none():
    """Feature list item 7: the time comes from this system's own measured runs (estimate.py), never a guess."""
    s = R.summarise(R.latest_scans(_conn()))
    assert "Estimated time" not in R.render_html(s, "src.test", "tgt.test")          # no estimate: nothing said
    s["estimate"] = {"hours": {"drive": 1.5, "mail": 2.0, "total": 3.5},
                     "basis": {"migrations": 21, "imports": 5}}
    page = R.render_html(s, "src.test", "tgt.test")
    assert "Estimated time: about 4 hours (1.5 for the files, 2.0 for the email)" in page and "migrations (21)" in page
    s["estimate"]["hours"] = {"drive": 0.6, "mail": 0.0, "total": 0.6}                # infinexcreation.com's
    assert "Estimated time: under an hour" in R.render_html(s, "src.test", "tgt.test")
