"""The source guard: counts of everything before, a comparison while the migration is open,
and Google's own audit log read for anything this tool's addresses changed."""
import source_guard as G
from db import bulk_seed_identities


def _state(files=None, mail=10, errors=None):
    return {"files": files or {}, "counts": {"mail": mail, "calendar": 3, "contacts": 2}, "errors": errors or {}}


def test_compare_names_what_was_deleted_created_modified_and_counts_that_fell():
    before = _state({"a": ["Plan", "2026-01-01"], "b": ["Budget", "2026-01-02"]}, mail=10)
    after = _state({"a": ["Plan", "2026-02-01"], "c": ["Copy of Form", "2026-10-19"]}, mail=9)
    got = {(c["what"], c.get("name")) for c in G.compare(before, after)}
    assert got == {("file gone (deleted or trashed)", "Budget"), ("file created", "Copy of Form"),
                   ("file modified", "Plan"), ("mail count went down", None)}
    assert G.compare(_state(mail=5), _state(mail=9)) == []          # mail arriving is not a change


def test_a_check_finds_a_change_and_what_bitport_did_in_the_log(db, settings):
    bulk_seed_identities(db, [("a@src", "a@tgt")])
    world = {"a@src": _state({"f1": ["Form", "2026-01-01"]})}
    G.snapshot(None, settings, db, read=lambda auth, st, u: world[u])
    assert G.check(None, settings, db, "42", read=lambda auth, st, u: world[u],
                   audit_fn=lambda st, since, cid: {"byBitport": [], "deletionsByOthers": []})["verdict"] == "CLEAN"
    world["a@src"] = _state({"f1": ["Form", "2026-01-01"], "f2": ["Copy of Form", "2026-10-19"]})
    bitport = [{"event": "copy", "item": "Copy of Form"}]
    rep = G.check(None, settings, db, "42", read=lambda auth, st, u: world[u],
                  audit_fn=lambda st, since, cid: {"byBitport": bitport, "deletionsByOthers": []})
    assert rep["verdict"] == "CHANGED" and rep["changes"][0]["name"] == "Copy of Form"
    assert rep["auditLog"]["byBitport"] == bitport
    assert G.latest(db)["latest"]["verdict"] == "CHANGED"


def test_what_could_not_be_read_is_incomplete_never_clean(db, settings):
    bulk_seed_identities(db, [("a@src", "a@tgt")])
    G.snapshot(None, settings, db, read=lambda auth, st, u: _state())
    rep = G.check(None, settings, db, "42", read=lambda auth, st, u: _state(errors={"drive": "403"}),
                  audit_fn=lambda st, since, cid: {"byBitport": [], "deletionsByOthers": []})
    assert rep["verdict"] == "INCOMPLETE"
    rep = G.check(None, settings, db, "42", read=lambda auth, st, u: _state(),
                  audit_fn=lambda st, since, cid: (_ for _ in ()).throw(RuntimeError("scope refused")))
    assert rep["verdict"] == "INCOMPLETE" and "scope refused" in rep["auditLog"]["error"]


def test_the_audit_log_learns_this_tools_addresses_from_its_own_token_log():
    def ev(ip, name, **p):
        return ({"ipAddress": ip, "id": {"time": "t"}, "actor": {"email": "u@src"}}, {"name": name}, p)
    log = {"token": [ev("9.9.9.9", "authorize", client_id="42"), ev("1.1.1.1", "authorize", client_id="7")],
           "drive": [ev("9.9.9.9", "download", doc_title="read only"), ev("9.9.9.9", "create", doc_title="Copy of Form"),
                     ev("5.5.5.5", "trash", doc_title="person binned it"), ev("1.1.1.1", "edit", doc_title="other app")],
           "admin": [], "calendar": []}
    out = G.audit(None, "since", "42", events=lambda app: log[app])
    assert out["bitportAddresses"] == ["9.9.9.9"]
    assert [r["item"] for r in out["byBitport"]] == ["Copy of Form"]
    assert [r["item"] for r in out["deletionsByOthers"]] == ["person binned it"]


def test_no_baseline_is_said_not_passed(db, settings):
    assert G.check(None, settings, db, "42", read=lambda *a: _state())["verdict"] == "NO_SNAPSHOT"


def test_the_loop_guards_an_open_migration_and_stops_it_on_a_bitport_change(monkeypatch, tmp_path):
    import json
    import api_server
    import domain_guard
    import lifecycle
    import run_watch
    import source_guard
    ledger = tmp_path / "m.db"
    ledger.write_text("")
    key = tmp_path / "k.json"
    key.write_text(json.dumps({"client_id": "42"}))
    monkeypatch.setattr(api_server, "_account_db_path", lambda aid: str(ledger))

    class St:
        source_domain, source_sa_key = "a.gov.np", str(key)
    monkeypatch.setattr("config.Settings", lambda account_id=None: St())

    class D:
        def __init__(self, path): pass
        def close(self): pass
    monkeypatch.setattr("db.MigrationDB", D)
    monkeypatch.setattr("auth.AuthManager", lambda st: None)
    monkeypatch.setattr(source_guard, "snapshot_taken", lambda d: "2026-10-19")
    opened = []
    monkeypatch.setattr(run_watch, "open_incident", lambda **k: opened.append(k) or (1, True))
    monkeypatch.setattr(source_guard, "check", lambda *a, **k: {
        "verdict": "CHANGED", "auditLog": {"byBitport": [{"app": "admin", "event": "AUTHORIZE_API_CLIENT_ACCESS", "item": ""},
                                                         {"app": "drive", "event": "copy", "item": "Copy of Form"}]}})
    monkeypatch.setattr(lifecycle, "state", lambda aid: {})
    stops = []
    monkeypatch.setattr(api_server, "_stop_account_jobs", lambda aid, why: stops.append((aid, why)) or 1)
    assert api_server._source_guard_one(5)["verdict"] == "CHANGED"
    assert opened and opened[0]["kind"] == "source_changed" and "Copy of Form" in opened[0]["summary"]
    assert stops and stops[0][0] == 5 and "Copy of Form" in stops[0][1]      # and the run is stopped
    opened.clear(); stops.clear()      # a whole source refusing: named for the operator, nothing stopped
    saved = (source_guard.check, api_server._guard_idle, source_guard.writer_was_last)
    monkeypatch.setattr(source_guard, "check", lambda *a, **k: {"verdict": "INCOMPLETE", "sourceUnreadable": True,
                        "unread": [{"user": "u@a.gov.np", "errors": {"drive": "401 unauthorized_client"}}]})
    monkeypatch.setattr(api_server, "_guard_idle", lambda aid, last: False)
    monkeypatch.setattr(source_guard, "writer_was_last", lambda d: False)
    api_server._source_guard_one(5)
    assert [o["kind"] for o in opened] == ["source_unreadable"] and "401" in opened[0]["summary"] and not stops
    source_guard.check, api_server._guard_idle, source_guard.writer_was_last = saved
    monkeypatch.setattr(lifecycle, "state", lambda aid: {"approved_at": "2026-10-20"})
    assert api_server._source_guard_one(5) is None                     # approved: no longer guarded
    monkeypatch.setattr(domain_guard, "is_protected", lambda d: False)
    monkeypatch.setattr(lifecycle, "state", lambda aid: {})
    assert api_server._source_guard_one(5)["verdict"] == "CHANGED"     # a sandbox with a baseline: guarded too


def test_each_counted_difference_is_explained_by_the_audit_log():
    """The two sources check each other: a count difference is looked up by file id."""
    def ev(ip, name, who="u@src"):
        return ({"ipAddress": ip, "actor": {"email": who}}, {"name": name})
    log = {"f1": [ev("9.9.9.9", "download"), ev("9.9.9.9", "create")],       # this tool
           "f2": [ev(None, "copy")],                                         # Google itself
           "f3": [ev("5.5.5.5", "edit", "person@src")],                       # a person
           "f4": []}                                                         # log lagging
    changes = [{"what": "file created", "id": i} for i in ("f1", "f2", "f3", "f4")] + [{"what": "mail count went down"}]
    got = G.explain(changes, {"9.9.9.9"}, events_for=lambda i: log[i])
    assert got[0]["by"].startswith("this tool") and got[0]["byTool"]
    assert got[1]["by"].startswith("Google itself") and not got[1]["byTool"]
    assert got[2]["by"].startswith("a person: person@src from 5.5.5.5")
    assert got[3]["by"].startswith("not in Google's audit log yet")
    assert "by" not in got[4]                                                 # no id: nothing to look up



def test_google_acting_for_a_user_is_its_own_finding():
    """The 10-19 pattern: a cross-organisation copy made Google write 'Copy of' a Form into
    the owner's Drive -- no app, no address. It stops a run like a change of Bitport's."""
    def ev(ip, name, title):
        return ({"ipAddress": ip, "id": {"time": "t"}, "actor": {"email": "u@src"}}, {"name": name},
                {"doc_title": title})
    log = {"token": [ev("9.9.9.9", "authorize", "")], "drive": [ev(None, "copy", "Copy of Form"),
                                                               ev("5.5.5.5", "edit", "a person's edit")],
           "admin": [], "calendar": []}
    out = G.audit(None, "since", "42", events=lambda app: log[app])
    assert [r["item"] for r in out["byGoogle"]] == ["Copy of Form"] and out["byBitport"] == []


def test_a_persons_upload_without_an_address_is_not_googles():
    """designzgenius, 13 Dec 2026: a person's new .psd was logged with no address on its upload, edit, acl and
    folder rows, and stopped account 11 as Google acting for Bitport."""
    def ev(ip, name, doc, title="Topik option 2.psd"):
        return ({"ipAddress": ip, "id": {"time": "t"}, "actor": {"email": "u@src"}}, {"name": name},
                {"doc_title": title, "doc_id": doc})
    psd = [ev(None, n, "p1") for n in ("upload", "edit", "change_acl_editors", "add_to_folder")]
    edited = [ev(None, "edit", "d1", "Brief"), ev("5.5.5.5", "edit", "d1", "Brief")]       # same file, a person's address
    log = {"token": [ev("9.9.9.9", "authorize", "")],
           "drive": psd + edited + [ev(None, "copy", "f1", "Copy of Form")], "admin": [], "calendar": []}
    out = G.audit(None, "since", "42", events=lambda app: log[app])
    assert [r["item"] for r in out["byGoogle"]] == ["Copy of Form"]


def test_the_fast_watch_stops_the_run_on_a_change(monkeypatch, tmp_path):
    import json
    import api_server
    import source_guard
    ledger = tmp_path / "m.db"
    ledger.write_text("")
    key = tmp_path / "k.json"
    key.write_text(json.dumps({"client_id": "42"}))
    monkeypatch.setattr(api_server, "_account_db_path", lambda aid: str(ledger))
    monkeypatch.setattr(api_server, "_account_jobs", lambda aid: [{"pid": 77, "job_name": "migrate"}])

    class St:
        source_domain, source_sa_key = "a.gov.np", str(key)
    monkeypatch.setattr("config.Settings", lambda account_id=None: St())

    class D:
        def __init__(self, path): pass
        def close(self): pass
    monkeypatch.setattr("db.MigrationDB", D)
    monkeypatch.setattr(source_guard, "snapshot_taken", lambda d: "2026-10-19")
    stops = []
    monkeypatch.setattr(api_server, "_stop_account_jobs", lambda aid, why: stops.append(why) or 1)
    monkeypatch.setattr(source_guard, "audit", lambda st, since, cid: {"byBitport": [], "byGoogle": []})
    assert api_server._source_guard_fast(5) == [] and stops == []
    monkeypatch.setattr(source_guard, "audit", lambda st, since, cid: {
        "byBitport": [], "byGoogle": [{"event": "copy", "item": "Copy of Form", "app": "drive"}]})
    assert api_server._source_guard_fast(5) and "Copy of Form" in stops[0]


def test_a_stop_by_the_guard_is_never_resumed_as_a_memory_pause():
    import run_watch
    assert "source-guard.auto-stop" in run_watch.STOP_ACTIONS


def test_first_changed_at_is_the_start_of_the_current_unbroken_run_of_changed(db):
    G.ensure_tables(db)
    with db.write() as c:
        for at, v in [("t1", "CHANGED"), ("t2", "CLEAN"), ("t3", "CHANGED"), ("t4", "CHANGED")]:
            c.execute("INSERT INTO source_guard_checks(checked_at, since, verdict, report) VALUES (?,?,?,?)",
                      (at, "s", v, "{}"))
    assert G.latest(db)["firstChangedAt"] == "t3"


def test_a_search_by_this_tool_is_a_read_not_a_change():
    """files.list with a query is logged as "search": four name lookups on a. stopped P3.7 run 8 (22 Nov 2026)."""
    def ev(ip, name, **p):
        return ({"ipAddress": ip, "id": {"time": "t"}, "actor": {"email": "u@src"}}, {"name": name}, p)
    log = {"token": [ev("9.9.9.9", "authorize", client_id="42")],
           "drive": [ev("9.9.9.9", "search"), ev("9.9.9.9", "edit", doc_title="a real change")],
           "admin": [], "calendar": []}
    out = G.audit(None, "since", "42", events=lambda app: log[app])
    assert [r["event"] for r in out["byBitport"]] == ["edit"]


def test_a_seed_on_the_source_is_never_stopped_by_the_guard(monkeypatch, tmp_path):
    """22 Nov 2026: the guard armed for the dharan rehearsal stopped a reseed of the sandbox a. 90 s in."""
    import json
    import api_server
    import source_guard
    ledger = tmp_path / "m.db"
    ledger.write_text("")
    key = tmp_path / "k.json"
    key.write_text(json.dumps({"client_id": "42"}))
    monkeypatch.setattr(api_server, "_account_db_path", lambda aid: str(ledger))
    monkeypatch.setattr(api_server, "_account_jobs", lambda aid: [{"pid": 77, "job_name": "seed"}])

    class St:
        source_domain, source_sa_key = "a.example", str(key)
    monkeypatch.setattr("config.Settings", lambda account_id=None: St())

    class D:
        def __init__(self, path): pass
        def close(self): pass
    monkeypatch.setattr("db.MigrationDB", D)
    monkeypatch.setattr(source_guard, "snapshot_taken", lambda d: "2026-10-19")
    stops = []
    monkeypatch.setattr(api_server, "_stop_account_jobs", lambda aid, why: stops.append(why) or 1)
    monkeypatch.setattr(source_guard, "audit", lambda st, since, cid: {
        "byBitport": [{"event": "create", "item": "Policies tracker 001", "app": "drive"}], "byGoogle": []})
    assert api_server._source_guard_fast(5) == [] and stops == []
    assert api_server._source_guard_one(5) is None and stops == []


def test_the_fast_watch_never_reads_from_before_the_baseline(monkeypatch, tmp_path):
    """Incident #263 (22 Nov 2026): the read position a seed left was replayed when the next job started --
    24 of the seed's own writes, all before the re-taken baseline, stopped a reset of b."""
    import json
    import api_server
    import source_guard
    ledger = tmp_path / "m.db"
    ledger.write_text("")
    key = tmp_path / "k.json"
    key.write_text(json.dumps({"client_id": "42"}))
    monkeypatch.setattr(api_server, "_account_db_path", lambda aid: str(ledger))
    monkeypatch.setattr(api_server, "_account_jobs", lambda aid: [{"pid": 77, "job_name": "reset target"}])

    class St:
        source_domain, source_sa_key = "a.example", str(key)
    monkeypatch.setattr("config.Settings", lambda account_id=None: St())

    class D:
        def __init__(self, path): pass
        def close(self): pass
    monkeypatch.setattr("db.MigrationDB", D)
    monkeypatch.setattr(source_guard, "snapshot_taken", lambda d: "2026-11-22T19:41:50Z")
    monkeypatch.setitem(api_server._GUARD_AUDIT_SINCE, 5, "2026-11-22T19:16:00.000Z")
    seen = []
    monkeypatch.setattr(source_guard, "audit", lambda st, since, cid: seen.append(since) or {"byBitport": [], "byGoogle": []})
    api_server._source_guard_fast(5)
    assert seen == ["2026-11-22T19:41:53.000Z"]      # the baseline plus Google's logging skew


def test_a_write_logged_just_after_the_baseline_second_is_in_the_baseline():
    """Incident #266 (23 Nov 2026): a write at 21:45:15.87 was logged 21:45:16.062, the baseline kept 21:45:16."""
    import source_guard
    assert source_guard.audit_floor("2026-11-22T21:45:16Z") > "2026-11-22T21:45:16.062Z"
    assert source_guard.audit_floor("2026-11-22T21:45:16.000Z") == "2026-11-22T21:45:19.000Z"


def test_a_seed_moves_the_guard_on_and_the_first_look_after_it_is_a_new_baseline(db, settings):
    """l3novo account 5, #380 (28 Nov 2026): the guard stood down through a seed by skipping its checks, so its audit
    cursor stayed before the seed; the first check after read all 177,727 of the seed's writes as Bitport's."""
    G.ensure_tables(db)
    with db.write() as c:
        c.execute("INSERT INTO source_guard_checks(checked_at, since, verdict, report) VALUES (?,?,?,?)",
                  ("2026-11-28T10:00:00Z", "2026-11-28T09:00:00Z", "CLEAN", "{}"))
    assert not G.writer_was_last(db)
    G.note_writer(db, "seed running")
    G.note_writer(db, "seed running")                       # one row while it runs, its time moved on
    rows = db.conn.execute("SELECT verdict, checked_at FROM source_guard_checks ORDER BY id").fetchall()
    assert [r[0] for r in rows] == ["CLEAN", "WRITER"] and rows[1][1] > "2026-11-28T10:00:00Z"
    assert G.writer_was_last(db)


def test_the_loop_notes_a_running_seed_then_rebaselines_instead_of_comparing(monkeypatch, tmp_path):
    import json
    import api_server
    import lifecycle
    import source_guard
    ledger = tmp_path / "m.db"
    ledger.write_text("")
    key = tmp_path / "k.json"
    key.write_text(json.dumps({"client_id": "42"}))
    monkeypatch.setattr(api_server, "_account_db_path", lambda aid: str(ledger))

    class St:
        source_domain, source_sa_key = "a.example", str(key)
    monkeypatch.setattr("config.Settings", lambda account_id=None: St())

    class D:
        def __init__(self, path): pass
        def close(self): pass
    monkeypatch.setattr("db.MigrationDB", D)
    monkeypatch.setattr("auth.AuthManager", lambda st: None)
    monkeypatch.setattr(lifecycle, "state", lambda aid: {})
    monkeypatch.setattr(source_guard, "snapshot_taken", lambda d: "2026-11-28")
    did = []
    monkeypatch.setattr(source_guard, "note_writer", lambda d, why: did.append("note"))
    monkeypatch.setattr(source_guard, "snapshot", lambda *a, **k: did.append("baseline"))
    monkeypatch.setattr(source_guard, "check", lambda *a, **k: did.append("check") or {"verdict": "CLEAN"})
    running = [True]
    monkeypatch.setattr(api_server, "_source_writer_running", lambda aid: running[0])
    assert api_server._source_guard_one(5) is None and did == ["note"]            # the seed writes: stand down, say so
    running[0] = False
    monkeypatch.setattr(source_guard, "writer_was_last", lambda d: True)
    assert api_server._source_guard_one(5)["verdict"] == "REBASELINED" and did[-1] == "baseline"
    monkeypatch.setattr(source_guard, "writer_was_last", lambda d: False)
    api_server._source_guard_one(5)
    assert did[-1] == "check"                                                       # then compared as usual


def test_a_writers_mark_gives_its_window_while_running_after_and_when_it_died(tmp_path, monkeypatch):
    """VM #39 (29 Nov 2026): a 16-second seed fell between two looks of the guard; its mark names its window."""
    import json
    import os
    monkeypatch.setattr(G, "WRITERS_DIR", str(tmp_path))
    assert G.writer_window("a.example") is None
    (tmp_path / "a.example.json").write_text(json.dumps({"started": "2026-11-29T02:08:08.000Z",
                                                         "ended": "2026-11-29T02:08:24.000Z"}))
    assert G.writer_window("A.example") == ("2026-11-29T02:08:08.000Z", "2026-11-29T02:08:24.000Z")
    (tmp_path / "a.example.json").write_text(json.dumps({"started": "s", "pid": os.getpid()}))
    assert G.writer_window("a.example")[1] > "2026"                      # alive: ends now
    (tmp_path / "a.example.json").write_text(json.dumps({"started": "s", "pid": 2 ** 22 + 7}))
    assert G.writer_window("a.example")[1].startswith("20")              # died unmarked: the mark's own time


def test_the_full_check_rebaselines_after_a_writer_it_never_saw_running(monkeypatch, tmp_path):
    import json
    import api_server
    import lifecycle
    import source_guard
    ledger = tmp_path / "m.db"
    ledger.write_text("")
    key = tmp_path / "k.json"
    key.write_text(json.dumps({"client_id": "42"}))
    monkeypatch.setattr(api_server, "_account_db_path", lambda aid: str(ledger))

    class St:
        source_domain, source_sa_key = "a.example", str(key)
    monkeypatch.setattr("config.Settings", lambda account_id=None: St())

    class D:
        def __init__(self, path): pass
        def close(self): pass
    monkeypatch.setattr("db.MigrationDB", D)
    monkeypatch.setattr("auth.AuthManager", lambda st: None)
    monkeypatch.setattr(lifecycle, "state", lambda aid: {})
    monkeypatch.setattr(api_server, "_source_writer_running", lambda aid: False)
    monkeypatch.setattr(source_guard, "snapshot_taken", lambda d: "2026-11-28")
    monkeypatch.setattr(source_guard, "last_checked", lambda d: "2026-11-29T02:05:00.000Z")
    monkeypatch.setattr(source_guard, "writer_window", lambda dom: ("2026-11-29T02:08:08.000Z", "2026-11-29T02:08:24.000Z"))
    noted = []
    monkeypatch.setattr(source_guard, "note_writer", lambda d, why: noted.append(why))
    monkeypatch.setattr(source_guard, "writer_was_last", lambda d: bool(noted))
    monkeypatch.setattr(source_guard, "snapshot", lambda *a, **k: noted.append("baseline"))
    monkeypatch.setattr(source_guard, "check", lambda *a, **k: {"verdict": "CHANGED"})
    assert api_server._source_guard_one(5)["verdict"] == "REBASELINED" and noted[-1] == "baseline"


def test_the_fast_watch_reads_from_after_a_writers_window(monkeypatch, tmp_path):
    import json
    import api_server
    import source_guard
    ledger = tmp_path / "m.db"
    ledger.write_text("")
    key = tmp_path / "k.json"
    key.write_text(json.dumps({"client_id": "42"}))
    monkeypatch.setattr(api_server, "_account_db_path", lambda aid: str(ledger))
    monkeypatch.setattr(api_server, "_account_jobs", lambda aid: [{"pid": 7, "job_name": "migrate"}])
    monkeypatch.setattr(api_server, "_source_writer_running", lambda aid: False)

    class St:
        source_domain, source_sa_key = "a.example", str(key)
    monkeypatch.setattr("config.Settings", lambda account_id=None: St())

    class D:
        def __init__(self, path): pass
        def close(self): pass
    monkeypatch.setattr("db.MigrationDB", D)
    monkeypatch.setattr(source_guard, "snapshot_taken", lambda d: "2026-11-28T00:00:00Z")
    monkeypatch.setattr(source_guard, "writer_window", lambda dom: ("2026-11-29T02:08:08.000Z", "2099-01-01T00:00:00.000Z"))
    read = []
    monkeypatch.setattr(source_guard, "audit", lambda st, since, cid: read.append(since) or {"byBitport": [], "byGoogle": []})
    api_server._GUARD_AUDIT_SINCE.pop(5, None)
    api_server._source_guard_fast(5)
    assert read == ["2099-01-01T00:00:00.000Z"]


def test_users_are_read_in_parallel_and_every_one_is_kept(monkeypatch):
    """rclone's checkers: 300 users one after another took ~25 min per look (a. -> b., 13 Dec 2026)."""
    import threading
    import time
    monkeypatch.setattr(G, "GUARD_READERS", 4)
    seen = set()

    def read(auth, settings, u):
        seen.add(threading.current_thread().name)
        time.sleep(0.05)
        return {"files": {u: [u, "t"]}, "counts": {}, "errors": {}}
    users = [f"u{i}@a.test" for i in range(8)]
    t0 = time.time()
    got = G._read_all(None, None, users, read)
    assert list(got) == users and all(got[u]["files"] == {u: [u, "t"]} for u in users)
    assert len(seen) > 1 and time.time() - t0 < 0.05 * 8


def test_stop_account_jobs_escalates_to_sigkill_after_30s(monkeypatch):
    import api_server
    import run_watch
    sent, sleeps = [], []
    monkeypatch.setattr(api_server, "_account_jobs", lambda aid: [{"pid": 4242, "job_name": "migrate"}])
    monkeypatch.setattr(api_server.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(api_server.os, "getpgid", lambda pid: 1)
    monkeypatch.setattr(api_server.subprocess, "run", lambda *a, **k: sent.append(("pkill", a[0][-1])))
    monkeypatch.setattr(api_server.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(api_server.job_admission, "note_stop", lambda pid: None)
    monkeypatch.setattr(api_server.threading, "Thread",
                        lambda target, args, daemon: type("T", (), {"start": lambda self: target(*args)})())
    monkeypatch.setattr(run_watch, "open_incident", lambda **k: (1, True))
    monkeypatch.setattr(api_server.cpdb, "begin_action", lambda *a, **k: 1)
    monkeypatch.setattr(api_server.cpdb, "finish_action", lambda *a, **k: None)
    api_server._stop_account_jobs(5, "test")
    assert (4242, 2) in sent and (4242, 0) in sent and (4242, 9) in sent and sleeps == [30]
    assert "source-guard.kill" in run_watch.STOP_ACTIONS


def test_backlog_verify_waits_for_the_import_of_a_user_whose_mail_it_owes(tmp_path):
    """Lesson 15: a user with mail deferred to Google's import and no mailbox count yet is not verified."""
    import json
    import api_server
    from config import DEFERRED_TO_DMS
    from db import MigrationDB
    path = str(tmp_path / "m.db")
    d = MigrationDB(path)
    d.log_audit("owed@a.com", "m1", "message", DEFERRED_TO_DMS, "")
    d.log_audit("counted@a.com", "m2", "message", DEFERRED_TO_DMS, "")
    d.log_audit("plain@a.com", "f1", "file", "SUCCESS", "")
    d.conn.execute("CREATE TABLE IF NOT EXISTS mail_count_checks (checked_at TEXT, report TEXT)")
    d.conn.execute("INSERT INTO mail_count_checks VALUES (?,?)",
                   ("2026-12-23T00:00:00Z", json.dumps({"users": [{"source": "counted@a.com", "verdict": "COUNTS_MATCH"}]})))
    d.conn.commit()
    got = api_server._not_waiting_on_the_import(d.conn, path, ["owed@a.com", "counted@a.com", "plain@a.com"])
    d.close()
    assert got == ["counted@a.com", "plain@a.com"]


def test_an_account_with_no_job_since_the_last_look_is_not_read_again(monkeypatch, tmp_path):
    """Lesson 101: the 300 users of a lapsed sandbox were read every 10 minutes (~25 min a look) with no job for days."""
    import json
    from datetime import datetime, timedelta, timezone
    import api_server
    import lifecycle
    import source_guard
    ledger = tmp_path / "m.db"
    ledger.write_text("")
    key = tmp_path / "k.json"
    key.write_text(json.dumps({"client_id": "42"}))
    monkeypatch.setattr(api_server, "_account_db_path", lambda aid: str(ledger))

    class St:
        source_domain, source_sa_key = "a.example", str(key)
    monkeypatch.setattr("config.Settings", lambda account_id=None: St())

    class D:
        def __init__(self, path): pass
        def close(self): pass
    monkeypatch.setattr("db.MigrationDB", D)
    monkeypatch.setattr("auth.AuthManager", lambda st: None)
    monkeypatch.setattr(lifecycle, "state", lambda aid: {})
    monkeypatch.setattr(api_server, "_source_writer_running", lambda aid: False)
    monkeypatch.setattr(source_guard, "snapshot_taken", lambda d: "2026-11-28")
    monkeypatch.setattr(source_guard, "writer_window", lambda dom: None)
    monkeypatch.setattr(source_guard, "writer_was_last", lambda d: False)
    did = []
    monkeypatch.setattr(source_guard, "check", lambda *a, **k: did.append("check") or {"verdict": "CLEAN"})
    iso = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    now = datetime.now(timezone.utc)
    last = [iso(now - timedelta(hours=1))]
    monkeypatch.setattr(source_guard, "last_checked", lambda d: last[0])
    events = []
    monkeypatch.setattr(api_server, "_account_jobs", lambda aid: [])

    class C:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, args): return type("R", (), {"fetchall": lambda s: [(e,) for e in events]})()
    monkeypatch.setattr("control_plane_db.ro", lambda: C())

    assert api_server._source_guard_one(5) is None and did == []                   # nothing ran: not read again
    events.append(iso(now - timedelta(minutes=5)))
    assert api_server._source_guard_one(5)["verdict"] == "CLEAN" and did == ["check"]   # a job since: read
    events.clear(); last[0] = iso(now - timedelta(days=2))
    api_server._source_guard_one(5)
    assert did == ["check", "check"]                                                # a day without a look: read
    last[0] = iso(now - timedelta(hours=1))
    api_server._source_guard_one(5, force=True)
    assert did[-1] == "check" and len(did) == 3                                     # forced (Check now): read


def test_a_tenant_that_refuses_every_read_is_not_read_to_the_end(monkeypatch):
    """a. after it lapsed: 300 users, each retried five times on every service, ~25 minutes a look (24 Dec 2026)."""
    monkeypatch.setattr(G, "GUARD_READERS", 4)
    users = [f"u{i}@s.example" for i in range(40)]
    read_ = []

    def dead(auth, settings, u):
        read_.append(u)
        return {"files": {}, "counts": {}, "errors": {s: "401 unauthorized_client" for s in G.SERVICES}}
    out = G._read_all(None, None, users, dead)
    assert len(read_) == 4 and set(out) == set(users)
    assert all(G._refused_everything(v) for v in out.values())
    assert G.compare({"files": {"f": ["a", "t"]}, "counts": {"mail": 5}}, out[users[-1]]) == []   # never a deletion
    read_.clear()

    def alive(auth, settings, u):
        read_.append(u)
        return {"files": {}, "counts": {"mail": 1}, "errors": {} if u != users[0] else {"drive": "500"}}
    assert set(G._read_all(None, None, users, alive)) == set(users) and len(read_) == 40       # one good user: all read


class _LedgerDB:
    """The two tables the guard keeps, on a real SQLite file."""
    def __init__(self, path):
        import sqlite3
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row

    def write(self):
        return self.conn

    def all_identities(self):
        return [{"source_email": u, "entity_type": "user"} for u in ("a@s.example", "b@s.example")]


def test_a_baseline_is_recorded_and_never_forgets_what_it_could_not_read(tmp_path):
    """Lesson 105: a writer's mark stayed the newest row, so a. retook its 300-user baseline every look for ten days;
    and a retake while the tenant was unreadable would have remembered every user as empty."""
    db = _LedgerDB(str(tmp_path / "m.db"))
    good = {"a@s.example": {"files": {"f1": ["doc", "t1"]}, "counts": {"mail": 7}, "errors": {}},
            "b@s.example": {"files": {"f2": ["pdf", "t2"]}, "counts": {"mail": 3}, "errors": {}}}
    G.snapshot(None, None, db, read=lambda auth, st, u: good[u])
    G.note_writer(db, "a seed ran")
    assert G.writer_was_last(db)
    dead = {"files": {}, "counts": {}, "errors": {s: "401" for s in G.SERVICES}}
    out = G.snapshot(None, None, db, read=lambda auth, st, u: dead if u == "a@s.example" else good[u])
    assert not G.writer_was_last(db) and out["keptFromBefore"] == 1           # recorded: the next look compares
    import json
    snap = {r["source_user"]: json.loads(r["state"]) for r in db.conn.execute("SELECT * FROM source_guard_snapshot")}
    assert snap["a@s.example"]["files"] == {"f1": ["doc", "t1"]} and snap["a@s.example"]["counts"] == {"mail": 7}
    assert snap["a@s.example"]["errors"] == {"calendar": "401", "contacts": "401"}   # never known: still unread


def test_a_source_that_refuses_every_read_is_named_unreadable(tmp_path):
    """Lesson 91: designz's old Workspace was suspended with data still owed, and nothing said so."""
    db = _LedgerDB(str(tmp_path / "m.db"))
    good = {"files": {"f1": ["doc", "t1"]}, "counts": {"mail": 7}, "errors": {}}
    dead = {"files": {}, "counts": {}, "errors": {s: "401 unauthorized_client" for s in G.SERVICES}}
    G.snapshot(None, None, db, read=lambda auth, st, u: good)
    audit = lambda *a: {}
    first = G.check(None, None, db, "cid", read=lambda a, s, u: dead, audit_fn=audit)
    assert first["sourceUnreadable"] and not first["wasUnreadable"]
    assert G.check(None, None, db, "cid", read=lambda a, s, u: dead, audit_fn=audit)["wasUnreadable"]   # said once
    one_alive = lambda a, s, u: good if u == "a@s.example" else dead
    assert not G.check(None, None, db, "cid", read=one_alive, audit_fn=audit)["sourceUnreadable"]



def test_a_writer_past_the_first_page_of_a_files_audit_events_is_still_found(monkeypatch):
    """Lesson 119: explain read only the newest 200 events of a changed file; a much-viewed file's 200 were all views,
    so its writer read "not in Google's audit log yet" at every check."""
    views = [{"ipAddress": "1.1.1.1", "actor": {"email": "reader@a.test"}, "events": [{"name": "view"}]}] * 200
    edit = [{"ipAddress": "2.2.2.2", "actor": {"email": "writer@a.test"}, "events": [{"name": "edit"}]}]
    pages = {None: {"items": views, "nextPageToken": "p2"}, "p2": {"items": edit}}

    class Svc:
        def activities(self):
            return self
        def list(self, **kw):
            assert kw.get("filters") == "doc_id==doc1"
            return type("R", (), {"execute": lambda _: pages[kw.get("pageToken")]})()
    monkeypatch.setattr(G, "_reports", lambda settings: Svc())
    got = G.explain([{"id": "doc1"}], {"9.9.9.9"}, settings=None, since="2026-12-26T00:00:00.000Z")
    assert "writer@a.test" in got[0]["by"] and not got[0]["byTool"], got
