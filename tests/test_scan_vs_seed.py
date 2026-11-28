"""The scan checked against the seeder's own record of what it put on the source (fableplan2 P5.3a)."""
import json
import sqlite3
from types import SimpleNamespace

import scan_vs_seed as V

LINE = ("  [p034@a.example.test] done in 1236.2s: 386 files, 9 folders, 0 comments, 1067 messages, 0 drafts, "
        "58 events, 2 secondary calendars, 0 chat messages in 0 spaces (not requested), 25 contacts, 20 tasks, "
        "vacation/pop/imap/fwd/delegate: 0/0/0/0/0\n")


def _ledger(rows):
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE discovery (source_user, scanned_at, file_count, shortcut_count, folder_count, "
              "messages_total, events_total, secondary_calendars, contacts_total, tasks_total)")
    c.executemany("INSERT INTO discovery VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    return c


def test_the_seed_log_line_is_read_as_the_seeded_counts(tmp_path):
    log = tmp_path / "seed.log"
    log.write_text("noise\n" + LINE)
    got = V.seeded(seed_log=str(log))["p034@a.example.test"]
    assert got == {"files": 386, "folders": 9, "messages": 1067, "drafts": 0, "events": 58,
                   "secondary_calendars": 2, "contacts": 25, "tasks": 20}


def test_inventory_and_manifest_lines_are_read_and_the_newest_wins(tmp_path):
    r = {"user": "U@a.test", "drive": {"total_files": 3, "folders": 1}, "gmail": {"messages": 5, "drafts": 0},
         "calendar": {"events": 4, "calendars": 1}, "contacts": {"contacts": 2}, "tasks": {"tasks": 1}}
    (tmp_path / "m.json").write_text(json.dumps({"per_user": [r]}))
    (tmp_path / "i.jsonl").write_text(json.dumps({**r, "drive": {"total_files": 7, "folders": 1}}) + "\n")
    got = V.seeded(inventory=str(tmp_path / "i.jsonl"), manifest=str(tmp_path / "m.json"))
    assert got["u@a.test"]["files"] == 7 and got["u@a.test"]["secondary_calendars"] == 1


def test_exact_offsets_and_unscanned_counts_are_each_named(tmp_path):
    log = tmp_path / "seed.log"
    log.write_text(LINE + LINE.replace("p034", "p035"))
    conn = _ledger([
        ("p034@a.example.test", "2026-11-28T01", 380, 6, 9, 1067, 58, 2, 25, 20),      # exact (files = 380 + 6 shortcuts)
        ("p035@a.example.test", "2026-11-28T01", 380, 6, 9, 1069, 58, 2, 25, None),    # +2 mail, tasks not scanned
        ("t01@a.example.test", "2026-11-28T01", 1, 0, 1, 1, 1, 0, 1, 1),               # not this seed's
    ])
    r = V.compare(V.seeded(seed_log=str(log)), V.scanned(conn))
    assert r["compared"] == 2 and not r["exact"] and r["scannedNotSeeded"] == ["t01@a.example.test"]
    assert r["metrics"]["files"]["equal"] == 2 and r["metrics"]["tasks"]["notScanned"] == 1
    assert r["metrics"]["messages"]["differ"] == [{"user": "p035@a.example.test", "seeded": 1067, "scanned": 1069, "delta": 2}]
    assert V.offsets(r) == {"messages": {2: 1}}
    assert "EXACT" not in V.report(r)


def test_the_scan_counts_every_owned_calendar_contacts_and_tasks():
    import discovery

    class Ex:
        def __init__(self, v): self.v = v
        def execute(self): return self.v

    class Cal:
        def events(self):
            return SimpleNamespace(list=lambda calendarId, **k: Ex({"items": [{"id": 1}] * (3 if calendarId == "primary" else 2)}))
        def calendarList(self):
            return SimpleNamespace(list=lambda **k: Ex({"items": [{"id": "primary", "primary": True, "accessRole": "owner"},
                                                                   {"id": "c2", "accessRole": "owner"},
                                                                   {"id": "shared", "accessRole": "reader"}]}))

    class People:
        def people(self):
            return SimpleNamespace(connections=lambda: SimpleNamespace(list=lambda **k: Ex({"connections": [{"resourceName": "people/1"}] * 4})))

    class Tasks:
        def tasklists(self): return SimpleNamespace(list=lambda **k: Ex({"items": [{"id": "L1"}]}))
        def tasks(self): return SimpleNamespace(list=lambda **k: Ex({"items": [{"id": "t"}] * 5}))

    auth = SimpleNamespace(source_calendar=lambda u: Cal(), source_people=lambda u: People(), source_tasks=lambda u: Tasks())
    got = discovery.scan_pim(auth, SimpleNamespace(max_retries=1, db_path=":memory:"), "u@a.test")
    assert got == {"events_total": 5, "secondary_calendars": 1, "contacts_total": 4, "tasks_total": 5, "task_lists": 1}


def test_the_seeder_writes_one_inventory_line_per_finished_user(tmp_path, monkeypatch):
    import sys
    import os
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data-generator"))
    import seed_sandbox
    args = SimpleNamespace(manifest=str(tmp_path / "sandbox_manifest.json"))
    seed_sandbox._record_inventory(args, {"user": "p001@a.test", "drive": {"total_files": 2}})
    seed_sandbox._record_inventory(args, {"user": "p002@a.test", "drive": {"total_files": 3}})
    lines = (tmp_path / "seed_inventory.jsonl").read_text().splitlines()
    assert [json.loads(x)["user"] for x in lines] == ["p001@a.test", "p002@a.test"]


def test_the_seeders_named_conventions_make_a_right_scan_exact():
    """Measured on the VM: the root folder, each secondary calendar's 3 events, a department lead's folder and 4 files."""
    seed = {"p007@a.test": {"files": 10, "folders": 3, "messages": 5, "events": 58, "secondary_calendars": 2,
                            "contacts": 25, "tasks": 20},
            "p008@a.test": {"files": 10, "folders": 3, "messages": 5, "events": 58, "secondary_calendars": 2,
                            "contacts": 25, "tasks": 20},
            "c01@a.test": {"files": 0, "folders": 0, "messages": 0, "events": 0, "secondary_calendars": 0,
                           "contacts": 0, "tasks": 0}}
    want, applied, earlier = V.expected(seed, leads={"p007"})
    assert want["p007@a.test"]["files"] == 14 and want["p007@a.test"]["folders"] == 5 and want["p007@a.test"]["events"] == 64
    assert want["p008@a.test"]["files"] == 10 and want["p008@a.test"]["folders"] == 4 and want["p008@a.test"]["events"] == 64
    assert earlier == ["c01@a.test"] and applied == {"root folder": 2, "secondary calendars' events": 2,
                                                     "department lead's folder": 1}


def test_department_leads_come_from_the_plan_alone():
    import os
    profile = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data-generator", "profiles", "org45.json")
    leads = V.department_leads(profile, 259, 0)
    assert {"p007", "p009", "p010", "p023"} <= leads and len(leads) <= 8


def test_a_users_secondary_calendars_never_share_a_name():
    """Two calendars drawing one name were one calendar holding both sets of events (4 of 28 users on the VM)."""
    import os
    import random
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data-generator"))
    import seed_sandbox as S
    names = ["Team Roadmap", "On-Call Rota", "Recruiting Pipeline", "Release Schedule", "Budget Reviews"]
    old = lambda u, n: [random.Random(S.stable_seed(u, 13 + i)).choice(names) for i in range(n)]   # noqa: E731
    users = [f"p{i:03d}@a.sarafgloabalexim.com" for i in range(1, 260)]
    clashed = [u for u in users if len(set(old(u, 2))) < 2]
    assert clashed                                                       # the bug was real at this size
    for u in users:
        got = S._calendar_names(u, 2, names)
        assert len(set(got)) == 2
        if u not in clashed:
            assert got == old(u, 2)                                      # unchanged where nothing clashed
    assert "p011@a.sarafgloabalexim.com" in clashed                      # one of the four the scan found
    assert len(set(S._calendar_names("x@a.test", 7, names))) == 7        # more calendars than names still distinct
