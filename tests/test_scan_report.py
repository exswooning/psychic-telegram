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
    assert s["users"] == 2 and s["files"] == 7 and s["messages"] == 107 and s["maxDepth"] == 3
    assert s["handWork"]["Google Sites"] == {"count": 1, "why": R.HAND_WORK["application/vnd.google-apps.site"][1],
                                             "users": ["a@x"]}
    assert s["handWork"]["Google Forms"]["users"] == ["b@x"] and s["largestOwner"] == "a@x"


def test_the_page_escapes_names_and_says_nothing_was_changed():
    s = R.summarise(R.latest_scans(_conn()))
    s["topUsers"][0]["user"] = "<script>x</script>"
    page = R.render_html(s, "src.test", "tgt.test")
    assert "<script>x" not in page and "&lt;script&gt;" in page and "Nothing was changed" in page
