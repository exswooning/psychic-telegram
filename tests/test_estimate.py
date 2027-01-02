"""How long a migration will take, before it starts (estimate.py, feature list item 7): the source scan at the rates
this box measured on its own finished runs -- never an assumed rate."""
import json
from contextlib import closing

import estimate
from db import MigrationDB
from tests.test_control_plane import cp  # noqa: F401 - the fixture
from tests.test_ui_for_ssh_ops import _signed_in, ledger  # noqa: F401 - the fixture


def _report(root, aid, name, job, items, sec):
    d = root / str(aid)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"migration-{name}.json").write_text(json.dumps(
        {"facts": {"run": {"name": job, "durationSec": sec}, "perf": {"itemsInRun": items}}}))


def test_the_drive_rate_is_measured_from_whole_migrations_only(tmp_path):
    _report(tmp_path, 3, "20261113T060606Z", "migrate", 102_808, 8_565)      # account 3, 13 Nov: ~43,200 an hour
    _report(tmp_path, 5, "20261204T070848Z", "migrate", 92_720, 9_938)
    _report(tmp_path, 5, "20261204T080000Z", "migrate", 900, 60)               # mostly start-up: not a rate
    _report(tmp_path, 13, "20261227T042550Z", "delta", 40_000, 200)           # a catch-up: how much changed, not speed
    assert sorted(round(r) for r in estimate.drive_rates(str(tmp_path))) == [33_587, 43_212]


def test_the_import_rate_is_measured_per_import(tmp_path):
    d = tmp_path / "5"
    d.mkdir()
    rows = [(0, 0), (3600 * 10, 50_000), (3600 * 20, 100_000),               # one import, 5,000 an hour
            (3600 * 21, 100), (3600 * 21.5, 4_000)]                           # a new one: too short to measure
    (d / "metrics.history.jsonl").write_text("".join(
        json.dumps({"read_at": t, "metrics": {"Emails imported": n}}) + "\n" for t, n in rows))
    assert estimate.import_rates(str(tmp_path)) == [5_000.0]


def test_the_estimate_adds_drive_and_the_import_and_says_when_it_has_no_rate():
    scan = {"files": 38_000, "folders": 2_000, "messages": 50_000, "largestBytes": 10**9}
    e = estimate.estimate(scan, [40_000.0, 30_000.0, 50_000.0], [5_000.0])
    assert e["hours"] == {"drive": 1.0, "mail": 10.0, "total": 11.0}
    assert e["basis"]["migrations"] == 3 and e["basis"]["itemsPerHour"] == 40_000
    big = estimate.estimate({**scan, "largestBytes": 1_500 * 10**9}, [40_000.0], [5_000.0])
    assert big["hours"]["drive"] == 48.0                    # 1.5 TB at Google's 750 GB a day: two days at least
    none = estimate.estimate(scan, [], [5_000.0])
    assert none["hours"] == {"drive": None, "mail": 10.0, "total": None}
    assert estimate.estimate({"files": 10}, [40_000.0], [])["hours"]["mail"] == 0.0   # no mail: nothing to wait for


def test_the_time_left_follows_what_has_landed_and_is_unknown_without_a_rate():
    est = {"scan": {"files": 900, "folders": 100, "messages": 2000}, "hours": {"drive": 10.0, "mail": 4.0, "total": 14.0}}
    assert estimate.hours_left(est, {"files": 0, "folders": 0, "emails": 0}) == 14.0
    assert estimate.hours_left(est, {"files": 450, "folders": 50, "emails": 500}) == 8.0
    assert estimate.hours_left(est, {"files": 2000, "folders": 100, "emails": 2000}) == 0.0        # more than was scanned
    assert estimate.hours_left({**est, "hours": {"drive": 10.0, "mail": None}}, {"files": 0, "folders": 0, "emails": 0}) is None
    assert estimate.hours_left({"scan": None}, {"files": 0, "folders": 0, "emails": 0}) is None


def test_the_page_gets_the_scan_and_the_estimate(cp, ledger, monkeypatch):  # noqa: F811
    me = _signed_in(cp, "estimate-boss@example.com", superadmin=True)
    assert cp.get(f"/api/v2/estimate?account_id={me}").json()["scan"] is None          # no scan yet
    with closing(MigrationDB(ledger.path)) as d:
        d.conn.execute("INSERT INTO discovery (source_user, file_count, folder_count, total_bytes, messages_total) "
                       "VALUES ('a@src.example', 9000, 1000, 5000000000, 20000)")
        d.conn.commit()
    monkeypatch.setattr(estimate, "_rates", lambda: ([40_000.0], [5_000.0]))
    v = cp.get(f"/api/v2/estimate?account_id={me}").json()
    assert (v["scan"]["users"], v["scan"]["files"], v["scan"]["messages"]) == (1, 9000, 20000)
    assert v["hours"] == {"drive": 0.2, "mail": 4.0, "total": 4.2}
    # Without the old Workspace's administrator no import runs, so its speed is no answer (lesson 234).
    monkeypatch.setenv("SOURCE_AUTH", "user")
    assert cp.get(f"/api/v2/estimate?account_id={me}").json()["hours"] == {"drive": 0.2, "mail": None, "total": None}
