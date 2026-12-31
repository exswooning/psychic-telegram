"""Four things the dharan 1:1 work found on 2026-10-23, each pinned."""
import base64
import json
import sqlite3

import known_issues
from gmail_engine import GmailMigrator


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode()


class TestMessageIdIsReadFromTheWholeHeaderBlock:
    """Live: Message-IDs at bytes 8,818 and 11,426 read as missing (an 8 KB window)."""

    def test_a_message_id_past_eight_kilobytes_is_found(self):
        hdr = "".join(f"Received: from relay{i}.example by mx.example; Mon, 1 Jan 2024 +0000\r\n" for i in range(160))
        assert len(hdr) > 8192
        assert GmailMigrator._message_id_header(_b64((hdr + "Message-ID: <deep@x>\r\n\r\nbody").encode())) == "<deep@x>"

    def test_one_in_the_body_is_not_the_header(self):
        assert GmailMigrator._message_id_header(_b64(b"Subject: s\r\n\r\nMessage-ID: <in-body@x>\r\n")) is None

    def test_an_ordinary_message_still_reads(self):
        assert GmailMigrator._message_id_header(_b64(b"Message-ID: <a@b>\nSubject: s\n\nhi")) == "<a@b>"


def _queue(conn, with_issue_column):
    extra = ", issue TEXT" if with_issue_column else ""
    conn.execute("CREATE TABLE verification_repair_queue (source_user TEXT, service TEXT, finding_key TEXT, "
                 f"category TEXT, item_id TEXT, state TEXT, detail TEXT, first_seen TEXT, last_seen TEXT, resolved_at TEXT{extra})")
    rows = [("info@a", "gmail", "k1", "differences", "s1", "QUEUED",
             json.dumps({"diffs": ["labels added on the target: ['INBOX']"]})),
            ("ward7@a", "gmail", "k2", "differences", "s2", "QUEUED",
             json.dumps({"diffs": ["labels added on the target: ['INBOX']"]})),
            ("info@a", "drive", "k3", "errors", None, "QUEUED",
             json.dumps("file 1: HTTP 403 ACCESS_TOKEN_SCOPE_INSUFFICIENT"))]
    for r in rows:
        conn.execute("INSERT INTO verification_repair_queue (source_user,service,finding_key,category,item_id,state,detail,"
                     "first_seen,last_seen) VALUES (?,?,?,?,?,?,?,'t','t')", r)


def test_a_queue_from_before_kinds_is_still_counted():
    """Live: the card read '0 findings fixed, 0 open' -- the column is only added on the
    next write, and the read-only summary counted nothing without it."""
    conn = sqlite3.connect(":memory:")
    _queue(conn, with_issue_column=False)
    kinds = {k["id"]: k for k in known_issues.summary(conn)["kinds"]}
    assert kinds["gmail.labels_added"]["open"] == 2
    assert kinds["drive.sheets_scope"]["openByCategory"] == {"errors": 1}      # couldn't-check, its own bar
    assert [u["user"] for u in known_issues.users_for(conn, "gmail.labels_added")] == ["info@a", "ward7@a"]


def test_the_dependency_preflight_reports_and_never_refuses(monkeypatch, auth, db, settings, identity):
    import migration_acceptance
    import user_profiles
    monkeypatch.setattr(user_profiles, "sync_profiles", lambda *a, **k: {"profiles": [
        {"status": "ERROR", "error": "Profile read-back still differs: name, languages"}]})
    settings.migrate_groups = False
    from tests.conftest import SRC_USER, TGT_USER
    got = migration_acceptance.dependency_preflight(auth, db, settings, SRC_USER, TGT_USER)
    assert got == ["Profile not reconciled: Profile read-back still differs: name, languages"]


def test_a_bot_message_reposted_with_attribution_is_named_not_lumped(auth, db, settings, identity):
    """Live: all 22 chat differences were Drive-bot messages the user re-posted as
    '[originally from users/...] <text>'. Still a difference -- just a named one."""
    import verify_sample as V
    from tests.conftest import SRC_USER, TGT_USER
    src, tgt = auth.source_chat(SRC_USER), auth.target_chat(TGT_USER)
    assert known_issues.classify("chat", {"diffs": ["posted by the user with an attribution: x"]}) == "chat.attributed"
    assert known_issues.classify("chat", {"diffs": ["Chat text differs"]}) == "chat.text"
    assert V.ALL_SERVICES  # module loads


def test_a_repair_reports_each_step_in_order(monkeypatch, auth, db, settings):
    import repair
    seen = []
    monkeypatch.setattr(repair, "fix_modified_times", lambda *a, **k: {})
    monkeypatch.setattr(repair, "reapply_owed_grants", lambda *a, **k: {})
    monkeypatch.setattr(repair, "survey", lambda d: {"total": 0})
    monkeypatch.setattr(repair, "clean_staging_drives", lambda *a, **k: {"errors": []})
    repair.run_all(db, auth, settings, apply=False, progress=lambda i, n, name: seen.append((i, n, name)))
    n = len(repair.REPAIR_STEPS)
    assert seen == [(1, n, "file times"), (2, n, "owed shares"), (3, n, "leftover staging drives"),
                    (4, n, "form links"), (5, n, "form editor"), (6, n, "proven link-mail holds"),
                    (7, n, "failure survey"),  # nothing failed: only what waits for a folder is left
                    (12, n, "items back in colleagues' folders")]


def test_a_running_repair_is_listed_with_its_step_and_no_pid(monkeypatch):
    import threading
    import api_server
    from fastapi.testclient import TestClient
    stop = threading.Event()
    t = threading.Thread(target=stop.wait, daemon=True)
    t.start()
    monkeypatch.setitem(api_server._REPAIR_THREADS, 5, t)
    monkeypatch.setitem(api_server._REPAIR_PROGRESS, 5, {"index": 7, "total": 10, "step": "Drive stragglers (re-walk)",
                                                          "startedAt": "2026-10-23T11:12:03Z"})
    monkeypatch.setattr(api_server.job_admission, "list_active", lambda: [])
    monkeypatch.setattr(api_server, "require_reader", lambda op: None)
    try:
        rows = TestClient(api_server.app).get("/api/v2/active-jobs").json()
    finally:
        stop.set()
    assert rows == [{"account_id": 5, "job_name": "repair", "pid": None, "started_at": "2026-10-23T11:12:03Z",
                     "progress": {"index": 7, "total": 10, "step": "Drive stragglers (re-walk)",
                                  "startedAt": "2026-10-23T11:12:03Z"}}]


def test_a_repair_re_walk_leaves_verification_to_the_one_to_one_run(db, settings):
    import repair
    from db import bulk_seed_identities
    bulk_seed_identities(db, [("u@src", "u@tgt")])
    settings.first_pass_acceptance = settings.verify_on_complete = True
    seen = []
    repair.retry_drive_stragglers(None, db, settings, apply=True, users=["u@src"],
                                  _migrate_user=lambda a, d, st, s, t, *x, **k: seen.append(st) or {"status": "DONE"})
    st = seen[0]
    assert (st.first_pass_acceptance, st.verify_on_complete, st.tally_on_complete) == (False, False, False)
    assert settings.first_pass_acceptance is True               # the run's own settings untouched


def test_a_repair_cut_off_by_a_restart_is_closed_at_startup(monkeypatch, tmp_path):
    """Live: repair 27 read 'running' after the API restarted, and the deploy guard
    refused for twelve hours over a thread that no longer existed."""
    import api_server
    from db import MigrationDB
    path = str(tmp_path / "m.db")
    d = MigrationDB(path)
    run = d.repair_started()
    monkeypatch.setattr(api_server.accounts_auth, "list_accounts", lambda: [{"id": 5}])
    monkeypatch.setattr(api_server, "_account_db_path", lambda aid: path)
    assert api_server._close_orphaned_repairs() == 1
    row = d.conn.execute("SELECT finished_at, error FROM repair_runs WHERE id=?", (run,)).fetchone()
    assert row["finished_at"] and "restarted" in row["error"]
    assert api_server._close_orphaned_repairs() == 0


def test_finished_repairs_show_with_the_finished_jobs(monkeypatch, tmp_path):
    """A repair is a thread, writes no job archive, and vanished from the Jobs page
    when it ended. Listed from repair_runs now, and opens to its summary."""
    import api_server
    from db import MigrationDB
    path = str(tmp_path / "m.db")
    d = MigrationDB(path)
    run = d.repair_started()
    d.repair_finished(run, "11 stranded item(s) re-imported; 7/13 drive straggler(s) re-copied")
    d.repair_started()                                           # still running: not "finished"
    monkeypatch.setattr(api_server, "_account_db_path", lambda aid: path)
    rows = api_server._repair_runs_as_jobs(5)
    assert [(r["runId"], r["name"], r["rc"]) for r in rows] == [(f"repair-{run}", "repair", 0)]
    assert rows[0]["lines"] == ["11 stranded item(s) re-imported", "7/13 drive straggler(s) re-copied"]
    assert api_server._repair_runs_as_jobs(5, run)[0]["lineCount"] == 2


def test_a_re_walk_that_fails_says_why(db, settings):
    import repair
    from db import bulk_seed_identities
    bulk_seed_identities(db, [("u@src", "u@tgt")])
    out = repair.retry_drive_stragglers(None, db, settings, apply=True, users=["u@src"],
        _migrate_user=lambda *a, **k: {"status": "FAILED", "failed_services": {"drive": "coverage incomplete"}})
    assert out["errors"] == ["u@src drive re-walk FAILED: drive: coverage incomplete"]


def test_a_per_account_child_still_reads_the_protected_domains(tmp_path, monkeypatch):
    """Live: Maintenance > Empty target data for account 7 refused at once -- its child had
    MIGRATION_DB = the account's ledger, the control-plane path followed it, and the domain
    guard could not read tenant_configs ("could not read configured tenant domains")."""
    import importlib.util
    import sqlite3
    import control_plane_db as cpdb
    import domain_guard as stubbed
    # The suite empties configured_domains(); load an untouched copy of the module.
    spec = importlib.util.spec_from_file_location("domain_guard_real", stubbed.__file__)
    domain_guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(domain_guard)
    cp = str(tmp_path / "control.db")
    cpdb.apply_migrations(cp)
    with sqlite3.connect(cp) as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(tenant_configs)")}
        row = {"account_id": 7, "side": "target", "domain": "s.example"}
        c.execute(f"INSERT INTO tenant_configs ({','.join(k for k in row if k in cols)}) VALUES "
                  f"({','.join('?' for k in row if k in cols)})", [v for k, v in row.items() if k in cols])
    ledger = str(tmp_path / "ledger.db")
    sqlite3.connect(ledger).close()
    monkeypatch.setenv("MIGRATION_DB", ledger)                 # what a per-account child is handed
    monkeypatch.setenv("CONTROL_PLANE_DB", cp)                  # what it inherits from its parent
    assert "s.example" in domain_guard.configured_domains()


def test_an_account_ledger_is_never_taken_for_the_control_plane(tmp_path, monkeypatch):
    import os
    import control_plane_db as cpdb
    monkeypatch.delenv("CONTROL_PLANE_DB", raising=False)
    monkeypatch.setenv("MIGRATION_DB", str(tmp_path / "data" / "accounts" / "7" / "migration.db"))
    assert cpdb._db_path() == os.path.join(os.path.dirname(os.path.abspath(cpdb.__file__)), "migration.db")
    monkeypatch.setenv("MIGRATION_DB", str(tmp_path / "control.db"))
    assert cpdb._db_path() == str(tmp_path / "control.db")
