"""A run's report is graded against the users it ran (their own tally and one-to-one
check), not left UNVERIFIED for want of a whole-tenant tally; one report per run."""
import json
import sqlite3

import run_report as R
from db import MigrationDB


def _ledger(tmp_path, tally_at="2026-10-18T06:40:00Z", verified_at="2026-10-18T06:41:00Z"):
    p = str(tmp_path / "m.db")
    d = MigrationDB(p)
    with d.write() as c:
        c.execute("INSERT INTO audit_log (source_user,item_id,item_type,status,timestamp) VALUES "
                  "('info@g.com','f1','file','SUCCESS','2026-10-18T06:33:00Z')")
        c.execute("INSERT INTO user_tally VALUES ('info@g.com','info@s.com',?,1.0,?)", (tally_at, json.dumps(
            {"services": {"drive_files": {"source": 121, "target": 136, "expected": 121},
                          "mail": {"source": 484, "target": 485, "expected": 484}}})))
        c.execute("INSERT INTO user_verification VALUES ('info@g.com','drive',?, 'IDENTICAL',25,25,136,?)",
                  (verified_at, json.dumps({"differences": [], "notes": ["sharing: all 9 grants matched"]})))
    d.close()
    return sqlite3.connect(p)


RUN = {"startedAt": "2026-10-18T06:32:48.869Z"}


def test_graded_from_the_users_the_run_wrote(tmp_path):
    f = R._run_users_fidelity(_ledger(tmp_path), RUN)
    assert f["countParity"] == 1.0 and f["checksumFailures"] == 0 and f["extraGrants"] == 0
    assert f["timestampsPreserved"] == 1.0 and f["aclFidelity"] == 1.0 and f["users"] == 1


def test_a_check_from_before_the_run_does_not_grade_it(tmp_path):
    assert R._run_users_fidelity(_ledger(tmp_path, tally_at="2026-10-17T00:00:00Z"), RUN) == {}


def test_per_user_rows_carry_services_and_counts(tmp_path):
    rows = R._per_user(_ledger(tmp_path))
    assert rows[0]["services"]["drive"]["identical"] == 25
    assert rows[0]["counts"]["drive_files"] == [121, 136]


def test_a_regrade_replaces_the_report_built_at_exit(tmp_path, monkeypatch):
    monkeypatch.setattr(R, "reports_dir", lambda aid: str(tmp_path))
    old = {"id": "migration-1", "kind": "migration", "facts": {"run": {"startedAt": "S"}}}
    (tmp_path / "migration-1.json").write_text(json.dumps(old))
    (tmp_path / "migration-1.human.pdf").write_text("x")
    R._drop_earlier_of_same_run({"id": "migration-2", "kind": "migration",
                                 "facts": {"run": {"startedAt": "S"}}}, 3)
    assert not (tmp_path / "migration-1.json").exists()
    assert not (tmp_path / "migration-1.human.pdf").exists()


def test_every_job_that_measures_the_tenants_regrades_the_report():
    import run_watch
    assert {"user-tally", "tally", "dms"} <= run_watch.REGRADE_AFTER


# -- lesson 141: a catch-up has no tally after it, only the check and the gate; its report read UNVERIFIED --------
def _gate(tmp_path, monkeypatch, per, as_of="2026-10-18T06:50:00Z"):
    monkeypatch.setattr(R, "reports_dir", lambda aid: str(tmp_path))
    (tmp_path / "parity-gate-latest.json").write_text(json.dumps({"verdict": "?", "asOf": as_of, "perUser": per}))


def test_a_run_is_graded_by_the_parity_gate_recorded_after_it(tmp_path, monkeypatch):
    conn = _ledger(tmp_path)
    _gate(tmp_path, monkeypatch, {"info@g.com": "PARITY", "other@g.com": "NOT_VERIFIED"})
    f = R._gate_fidelity(13, conn, RUN)
    assert (f["source"], f["users"], f["countParity"], f["checksumFailures"]) == ("parity gate", 1, 1.0, 0)
    _gate(tmp_path, monkeypatch, {"info@g.com": "NOT_PARITY"})               # a user this run wrote is not at parity
    assert R._gate_fidelity(13, conn, RUN) == {}
    _gate(tmp_path, monkeypatch, {"info@g.com": "PARITY"}, as_of="2026-10-18T06:00:00Z")      # from before the run
    assert R._gate_fidelity(13, conn, RUN) == {}
    _gate(tmp_path, monkeypatch, {"info@g.com": "PARITY", "other@g.com": "PARITY"})
    assert R._gate_fidelity(13, conn, {"startedAt": "2026-10-19T00:00:00Z"}) == {}          # gate older than the run
    _gate(tmp_path, monkeypatch, {"info@g.com": "PARITY", "other@g.com": "PARITY"}, as_of="2026-10-19T01:00:00Z")
    assert R._gate_fidelity(13, conn, {"startedAt": "2026-10-19T00:00:00Z"})["users"] == 2   # wrote nothing: every user


def test_a_catch_up_report_reads_fidelity_from_the_gate_not_unknown(tmp_path, monkeypatch, settings):
    conn = _ledger(tmp_path, tally_at="2026-10-17T00:00:00Z")              # only an old tally: not this run's
    _gate(tmp_path, monkeypatch, {"info@g.com": "PARITY"})
    settings.account_id = 13
    facts = R.collect_facts(type("D", (), {"conn": conn})(), settings, run={**RUN, "returnCode": 0,
                                                                              "finishedAt": "2026-10-18T06:40:00Z"})
    assert facts["fidelity"]["source"] == "parity gate"
    report = R.build_report(facts, account_id=13)
    assert [r["id"] for r in report["benchmarks"]["results"]
            if r["category"] == "fidelity" and r["required"] and r["status"] == "unknown"] == []


def test_the_gate_rebuilds_only_a_report_still_unverified(monkeypatch):
    import run_watch
    monkeypatch.setattr(run_watch, "list_runs", lambda aid, limit=200: [
        {"jobName": "delta", "finishedAt": "F", "rc": 0, "startedAt": "S"}])
    built = []
    make = lambda aid, job, kind, run: built.append((aid, job, run["startedAt"]))      # noqa: E731
    monkeypatch.setattr(R, "list_reports", lambda aid: [{"kind": "migration", "verdict": "PASS"}])
    run_watch.regrade_last_migration(13, make, only_unverified=True)
    assert built == []
    monkeypatch.setattr(R, "list_reports", lambda aid: [{"kind": "migration", "verdict": "UNVERIFIED"}])
    run_watch.regrade_last_migration(13, make, only_unverified=True)
    assert built == [(13, "delta", "S")]


def test_the_parity_gate_follow_on_regrades_the_last_run(monkeypatch):
    import api_server
    import parity_gate
    import run_watch
    monkeypatch.setattr(parity_gate, "record", lambda aid, path: {"verdict": "PARITY"})
    monkeypatch.setattr(api_server, "_account_db_path", lambda aid: "/nowhere.db")
    seen = []
    monkeypatch.setattr(run_watch, "regrade_last_migration",
                        lambda aid, make, only_unverified=False: seen.append((aid, make, only_unverified)))
    api_server._follow_on("parity-gate", 13)
    assert seen == [(13, api_server._watch_make_report, True)]
