"""The parity gate: PARITY only when every user's every service is identical or accepted."""
import sqlite3
from types import SimpleNamespace

import parity_gate as G

U1, U2 = "a@s.test", "b@s.test"


def _ledger(verdicts, findings=(), audit=()):
    c = sqlite3.connect(":memory:")
    c.executescript("""
        CREATE TABLE identity_map(source_email TEXT, entity_type TEXT);
        CREATE TABLE user_verification(source_user TEXT, service TEXT, verdict TEXT, verified_at TEXT, payload TEXT);
        CREATE TABLE mail_reconciliation_items(source_user TEXT, checked_at TEXT);
        CREATE TABLE verification_repair_queue(source_user TEXT, service TEXT, category TEXT, item_id TEXT,
            detail TEXT, issue TEXT, state TEXT);
        CREATE TABLE audit_log(source_user TEXT, item_type TEXT, status TEXT, error_message TEXT, timestamp TEXT);""")
    users = {u for u, _, _ in verdicts}
    c.executemany("INSERT INTO identity_map VALUES(?, 'user')", [(u,) for u in users])
    c.executemany("INSERT INTO user_verification VALUES(?,?,?, '2026-11-15T10:00:00Z', ?)",
                  [(u, s, v, '{"extras": [1, 2]}') for u, s, v in verdicts])
    c.executemany("INSERT INTO verification_repair_queue VALUES(?,?,?,?,?,?, 'OPEN')", findings)
    c.executemany("INSERT INTO audit_log VALUES(?,?,?,?, '2026-11-15T09:00:00Z')", audit)
    return c


def _all(user, verdict="IDENTICAL", **override):
    return [(user, s, override.get(s, verdict)) for s in G.SERVICES]


def test_every_service_identical_is_parity():
    r = G.assess(_ledger(_all(U1) + _all(U2)))
    assert r["verdict"] == "PARITY" and r["usersAtParity"] == 2


def test_without_an_administrator_nobodys_directory_entry_is_waited_for(monkeypatch):
    """Nobody can read a profile in the old Workspace then, so none is checked: the verdict could never be PARITY (lesson 273)."""
    monkeypatch.setattr("domain_guard.ledger_account", lambda path: 9)
    monkeypatch.setattr("config.Settings", lambda account_id: SimpleNamespace(source_auth=how))
    checked = [v for v in _all(U1) if v[1] != "directory"]
    how = "user"
    assert G.assess(_ledger(checked))["verdict"] == "PARITY"
    assert G.assess(_ledger([v for v in checked if v[1] != "tasks"]))["verdict"] == "UNVERIFIED"
    how = "admin"
    assert [u["service"] for u in G.assess(_ledger(checked))["unverified"]] == ["directory"]
    monkeypatch.setattr("config.Settings", lambda account_id: 1 / 0)
    assert G.assess(_ledger(checked))["verdict"] == "UNVERIFIED"      # cannot tell: everything has to be checked


def test_a_service_never_checked_is_unverified_never_a_pass():
    v = [x for x in _all(U1) if x[1] != "tasks"]
    assert G.assess(_ledger(v))["verdict"] == "UNVERIFIED"
    assert G.assess(_ledger(_all(U1, tasks="INCOMPLETE")))["verdict"] == "UNVERIFIED"


def test_an_unexplained_difference_fails_and_is_named():
    r = G.assess(_ledger(_all(U1, drive="DIFFERENCES"),
                         [(U1, "drive", "differences", "f1", '{"diffs": ["something odd"]}', "unclassified")]))
    assert r["verdict"] == "NOT_PARITY"
    assert r["differences"][0]["kind"] == "unclassified" and r["differences"][0]["how"] == "person"


def test_a_difference_with_no_finding_is_named_from_the_saved_check():
    r = G.assess(_ledger(_all(U1, gmail="DIFFERENCES")))
    assert r["verdict"] == "NOT_PARITY" and r["differences"][0]["kind"] == "gmail.extras"
    assert r["differences"][0]["detail"] == "2 in the saved check"


def test_a_check_older_than_the_last_change_is_stale_never_a_pass():
    c = _ledger(_all(U1))
    c.execute("INSERT INTO mail_reconciliation_items VALUES(?, '2026-11-15T11:00:00Z')", (U1,))
    r = G.assess(c)
    assert r["verdict"] == "UNVERIFIED" and r["unverified"][0]["verdict"].startswith("STALE")
    assert [u["service"] for u in r["unverified"]] == ["gmail"], "a mail change leaves the other services' checks standing"


def test_a_change_nobody_can_place_makes_every_service_stale():
    c = _ledger(_all(U1))
    c.execute("INSERT INTO audit_log VALUES(?, 'mystery', 'SUCCESS', '', '2026-11-15T11:00:00Z')", (U1,))
    assert len(G.assess(c)["unverified"]) == len(G.SERVICES)


def test_a_kind_no_api_can_carry_is_accepted():
    r = G.assess(_ledger(_all(U1, drive="DIFFERENCES"),
                         [(U1, "drive", "differences", "f1", "relinked", "drive.form_relinked")]))
    assert r["verdict"] == "PARITY" and len(r["accepted"]) == 1


def test_the_operators_accepted_difference_passes():
    accepted = [{"sourceUser": U1, "item": "Form image X", "why": "operator accepted"}]
    r = G.assess(_ledger(_all(U1, drive="DIFFERENCES"),
                         [(U1, "drive", "differences", "f1", "Form item 1 (Form image X) missing", "unclassified")]),
                 accepted)
    assert r["verdict"] == "PARITY" and r["accepted"][0]["why"] == "operator accepted"


def test_an_accepted_kind_passes_on_its_own_domain_only():
    # Operator, 13 Dec 2026: a. -> b.'s events cancelled on the source after the migration.
    accepted = [{"kind": "calendar.cancelled_on_source", "sourceDomain": "s.test", "why": "deleted on the source"}]
    finding = lambda u: (u, "calendar", "differences", "e1", "status: 'cancelled' -> 'confirmed'",  # noqa: E731
                         "calendar.cancelled_on_source")
    r = G.assess(_ledger(_all(U1, calendar="DIFFERENCES"), [finding(U1)]), accepted)
    assert r["verdict"] == "PARITY" and r["accepted"][0]["why"] == "deleted on the source"
    other = "c@client.test"
    r = G.assess(_ledger(_all(other, calendar="DIFFERENCES"), [finding(other)]), accepted)
    assert r["verdict"] == "NOT_PARITY"


def test_a_repair_owed_fails_but_says_bitport_does_it():
    r = G.assess(_ledger(_all(U1, gmail="DIFFERENCES"),
                         [(U1, "gmail", "differences", "m1", "labels added on the target: ['INBOX']", "gmail.labels_added")]))
    assert r["verdict"] == "NOT_PARITY" and r["differences"][0]["how"] == "auto"


def test_explained_remainder_is_listed_and_does_not_fail():
    r = G.assess(_ledger(_all(U1), audit=[(U1, "acl", "SKIPPED_UNMAPPED_IDENTITY", "orphaned")]), dms_failed=17)
    assert r["verdict"] == "PARITY"
    assert {x["status"] for x in r["remainder"]} == {"SKIPPED_UNMAPPED_IDENTITY", "DMS_FAILED"}


def test_a_failed_item_fails_the_gate():
    r = G.assess(_ledger(_all(U1), audit=[(U1, "file", "FAILED", "boom")]))
    assert r["verdict"] == "NOT_PARITY"


def test_every_kind_the_gate_finds_by_itself_has_a_name():
    """They showed "Something that has no name yet" on Home and on the client's page (lesson 276)."""
    import known_issues
    for kind in ["shared_drive.not_copied", "run.failed", *(f"{s}.{b}" for s in G.SERVICES for b in G.BUCKETS)]:
        title, todo = known_issues.for_a_person(kind)
        assert "no name" not in title and todo, kind


def test_a_shared_drive_that_stays_behind_goes_by_its_own_name():
    """It stood under one of its members, who can do nothing about it."""
    c = _ledger(_all(U1))
    c.execute("ALTER TABLE audit_log ADD COLUMN item_id TEXT")
    c.execute("INSERT INTO audit_log(source_user, item_type, status, error_message, timestamp, item_id) VALUES "
              "(?, 'shared_drive', 'SKIPPED_NO_READABLE_MEMBER', 'Archive: nobody may see who is in it', '2026-11-15T09:00:00Z', '0A1')", (U1,))
    r = G.assess(c)
    assert r["differences"][0]["name"] == "Archive" and "users: Archive" in G.report(r)


def test_the_report_reads_plainly():
    text = G.report(G.assess(_ledger(_all(U1, drive="DIFFERENCES"),
                                     [(U1, "drive", "differences", "f1", "x", "drive.grant_missing")])))
    assert text.startswith("PARITY GATE: NOT_PARITY") and "Bitport repairs it" in text


def test_record_writes_the_verdict_and_opens_then_closes_an_incident(tmp_path, monkeypatch):
    import run_watch
    monkeypatch.setattr(G, "HERE", tmp_path)
    opened, closed = [], []
    monkeypatch.setattr(run_watch, "open_incident", lambda **kw: opened.append(kw) or (1, True))
    monkeypatch.setattr(run_watch, "list_incidents", lambda status=None, **k: (
        [{"id": 9, "fingerprint": "parity_gate:3"}] if status == "open" else []))
    monkeypatch.setattr(run_watch, "resolve", lambda i, why: closed.append(i))
    db = tmp_path / "ledger.db"
    src = _ledger(_all(U1, drive="DIFFERENCES"), [(U1, "drive", "differences", "f1", "x", "unclassified")])
    src.commit(); src.backup(dst := sqlite3.connect(db)); dst.close()
    assert G.record(3, str(db))["verdict"] == "NOT_PARITY"
    assert opened and opened[0]["fingerprint"] == "parity_gate:3" and not closed
    assert (tmp_path / "logs" / "reports" / "3" / "parity-gate-latest.json").exists()
    src2 = _ledger(_all(U1)); src2.commit(); db.unlink(); src2.backup(dst := sqlite3.connect(db)); dst.close()
    assert G.record(3, str(db))["verdict"] == "PARITY" and closed == [9]


def test_parity_closes_an_acknowledged_gate_incident_and_reads_them_all(tmp_path, monkeypatch):
    """Lesson 118: PARITY closed the gate's incident only if it was open AND among the account's newest 100 open
    ones; an acknowledged one, or one older than that, never closed."""
    import run_watch
    monkeypatch.setattr(G, "HERE", tmp_path)
    asked, closed = [], []
    def incidents(status=None, account_id=None, limit=100):
        asked.append((status, limit))
        return [{"id": 7, "fingerprint": "parity_gate:3"}] if status == "acknowledged" else []
    monkeypatch.setattr(run_watch, "list_incidents", incidents)
    monkeypatch.setattr(run_watch, "resolve", lambda i, why: closed.append(i))
    db = tmp_path / "ledger.db"
    src = _ledger(_all(U1)); src.commit(); src.backup(dst := sqlite3.connect(db)); dst.close()
    assert G.record(3, str(db))["verdict"] == "PARITY" and closed == [7]
    assert all(limit is None for _, limit in asked) and {s for s, _ in asked} == {"open", "acknowledged"}


def test_every_audit_type_the_code_writes_names_its_service():
    """An unplaced type reads as a change to every service (dms_duplicate made 5 directory checks STALE)."""
    import glob, os, re
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    written = set()
    for f in glob.glob(os.path.join(root, "*.py")):
        written |= set(re.findall(r"log_audit\(\s*[^,]+,\s*[^,]+,\s*\"([a-z_]+)\"", open(f, encoding="utf-8").read()))
    assert written and not written - set(G.SERVICE_OF) - G.EVERY_SERVICE, sorted(written - set(G.SERVICE_OF) - G.EVERY_SERVICE)


def test_a_finding_the_repair_handed_to_a_person_is_a_persons_even_of_an_automatic_kind():
    """t02, VM, 29 Nov 2026: a download_upload Doc rendering differently (drive.native_structure, automatic in other
    cases) was handed to a person by the repair, and the gate still said Bitport would fix it."""
    c = _ledger(_all(U1, drive="DIFFERENCES"),
                [(U1, "drive", "differences", "f1", "page 1 renders differently", "drive.native_structure")])
    assert G.assess(c)["differences"][0]["how"] == "auto"
    c.execute("UPDATE verification_repair_queue SET state='NEEDS_ATTENTION'")
    assert G.assess(c)["differences"][0]["how"] == "person"


def test_accepted_kinds_are_per_source_domain(monkeypatch):
    monkeypatch.setattr(G, "_accepted_list", lambda: [
        {"kind": "calendar.cancelled_on_source", "sourceDomain": "a.test", "why": "deleted on the source"},
        {"kind": "form-image", "item": "X", "why": "one item only"}])
    assert G.accepted_kinds("A.test") == {"calendar.cancelled_on_source": "deleted on the source"}
    assert G.accepted_kinds("client.test") == {} and G.accepted_kinds("") == {}

