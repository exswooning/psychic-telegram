"""The verification page reads what the checker stored, and can ask for it again.

Two rules matter more than the shape of the JSON:
  * a user nobody has checked is NOT_VERIFIED -- an empty row must never read as a pass;
  * a check that found differences must not look like a crashed job to whatever watches
    job exit codes.
"""
import os
import tempfile

import pytest

pytest.importorskip("httpx2", reason="starlette TestClient needs httpx2")
from fastapi.testclient import TestClient  # noqa: E402

import api_server  # noqa: E402
import control_plane_db as cpdb  # noqa: E402
from db import MigrationDB  # noqa: E402


@pytest.fixture
def cp(monkeypatch, tmp_path):
    path = tempfile.mktemp(suffix=".db")
    monkeypatch.setenv("MIGRATION_DB", path)
    monkeypatch.setenv("BITPORT_SIGNUP_OPEN", "1")
    MigrationDB(path)
    cpdb.apply_migrations()
    ledger = str(tmp_path / "ledger.db")
    monkeypatch.setattr(api_server, "_ledger_path", lambda aid: ledger)
    with TestClient(api_server.app) as client:
        client.ledger = MigrationDB(ledger)
        yield client
    try:
        os.unlink(path)
    except OSError:
        pass


def _signup(client, email="a@example.com"):
    r = client.post("/api/v2/auth/signup", json={"email": email, "password": "hunter22222", "name": "Tester"})
    assert r.status_code == 200, r.text
    return client.get("/api/v2/auth/me").json()["id"]


def _users(db, *names):
    for n in names:
        db.conn.execute("INSERT OR REPLACE INTO identity_map(source_email, target_email, entity_type, status) "
                        "VALUES (?,?,?,?)", (f"{n}@a.com", f"{n}@b.com", "user", "DONE"))
    db.conn.commit()


def _row(db, user, svc, verdict, **payload):
    db.save_user_verification(f"{user}@a.com", svc, verdict, 5, 5 if verdict == "IDENTICAL" else 3, 40,
                              {"counts": {"differences": 2 if verdict == "DIFFERENCES" else 0},
                               "differences": [{"item": "x"}] if verdict == "DIFFERENCES" else [],
                               # a current check that recorded its coverage (older rows read INCOMPLETE)
                               "scopeVersion": 2, "coverageComplete": True, **payload})


class TestTheView:
    def test_it_needs_a_login(self, cp):
        assert cp.get("/api/v2/one-to-one").status_code in (401, 403)

    def test_a_user_nobody_checked_is_not_verified_rather_than_fine(self, cp):
        aid = _signup(cp)
        _users(cp.ledger, "ann", "bob")
        _row(cp.ledger, "ann", "drive", "IDENTICAL")
        v = cp.get("/api/v2/one-to-one", params={"account_id": aid}).json()
        by = {u["user"]: u for u in v["users"]}
        assert by["ann@a.com"]["verdict"] == "IDENTICAL"
        assert by["bob@a.com"]["verdict"] == "NOT_VERIFIED" and by["bob@a.com"]["services"] == []
        assert v["totals"] == {"IDENTICAL": 1, "DIFFERENCES": 0, "INCOMPLETE": 0, "NOT_VERIFIED": 1}

    def test_a_users_verdict_is_their_worst_service(self, cp):
        aid = _signup(cp)
        _users(cp.ledger, "ann")
        _row(cp.ledger, "ann", "drive", "IDENTICAL")
        _row(cp.ledger, "ann", "gmail", "DIFFERENCES")
        _row(cp.ledger, "ann", "tasks", "INCOMPLETE")
        u = cp.get("/api/v2/one-to-one", params={"account_id": aid}).json()["users"][0]
        assert u["verdict"] == "DIFFERENCES" and [s["service"] for s in u["services"]] == ["drive", "gmail", "tasks"]

    def test_what_is_wrong_and_how_much_was_sampled_reach_the_page(self, cp):
        aid = _signup(cp)
        _users(cp.ledger, "ann")
        _row(cp.ledger, "ann", "gmail", "DIFFERENCES")
        s = cp.get("/api/v2/one-to-one", params={"account_id": aid}).json()["users"][0]["services"][0]
        assert s["sampledOf"] == 40 and s["checked"] == 5 and s["differences"] == [{"item": "x"}]
        assert s["counts"]["differences"] == 2 and s["verifiedAt"]

    def test_a_ledger_from_before_the_table_existed_reads_as_nothing_verified(self, cp):
        aid = _signup(cp)
        _users(cp.ledger, "ann")
        cp.ledger.conn.execute("DROP TABLE user_verification")
        cp.ledger.conn.commit()
        assert cp.get("/api/v2/one-to-one", params={"account_id": aid}).json()["users"][0]["verdict"] == "NOT_VERIFIED"

    def test_it_reports_whether_it_runs_on_its_own(self, cp):
        aid = _signup(cp)
        v = cp.get("/api/v2/one-to-one", params={"account_id": aid}).json()
        assert v["onComplete"] is True and v["perService"] == 25

    def test_another_accounts_page_is_not_readable(self, cp):
        aid = _signup(cp)
        assert cp.get("/api/v2/one-to-one", params={"account_id": aid + 5}).status_code == 403


class TestVerifyNow:
    def _capture(self, monkeypatch):
        seen = {}
        monkeypatch.setattr(api_server, "_run_admitted",
                            lambda argv, aid, name, env=None: (seen.update(argv=argv, name=name, aid=aid) or (True, "started")))
        return seen

    def test_it_launches_the_checker_as_its_own_job_with_the_usual_sample(self, cp, monkeypatch):
        aid = _signup(cp)
        seen = self._capture(monkeypatch)
        r = cp.post("/api/v2/one-to-one/run", json={"reason": "check them", "account_id": aid})
        assert r.status_code == 200 and r.json()["ok"] is True
        assert seen["name"] == "verify" and seen["argv"][1] == "verify_sample.py"
        assert seen["argv"][seen["argv"].index("--limit") + 1] == "25"
        assert ["--account-id", str(aid)] == seen["argv"][2:4]

    def test_it_can_be_pointed_at_chosen_users_and_a_chosen_sample(self, cp, monkeypatch):
        aid = _signup(cp)
        seen = self._capture(monkeypatch)
        cp.post("/api/v2/one-to-one/run", json={"reason": "check them", "account_id": aid, "limit": 7,
                                                  "users": ["ann@a.com", "bob@a.com"]})
        a = seen["argv"]
        assert a[a.index("--limit") + 1] == "7"
        assert [a[i + 1] for i, x in enumerate(a) if x == "--user"] == ["ann@a.com", "bob@a.com"]

    def test_zero_means_every_item_so_no_limit_is_passed(self, cp, monkeypatch):
        aid = _signup(cp)
        seen = self._capture(monkeypatch)
        cp.post("/api/v2/one-to-one/run", json={"reason": "all of it", "account_id": aid, "limit": 0})
        assert "--limit" not in seen["argv"]

    def test_a_full_check_is_refused_while_the_dms_imports(self, cp, monkeypatch):
        aid = _signup(cp)
        seen = self._capture(monkeypatch)
        monkeypatch.setattr(api_server.job_admission, "list_active",
                            lambda: [{"account_id": aid, "job_name": "dms", "pid": 1}])
        monkeypatch.setattr(api_server.job_admission, "is_live", lambda j: True)
        r = cp.post("/api/v2/one-to-one/run", json={"reason": "all of it", "account_id": aid, "limit": 0}).json()
        assert r["ok"] is False and "DMS is importing" in r["detail"]
        assert "argv" not in seen
        # a sample is not refused, nor is a full check once the DMS is gone
        assert cp.post("/api/v2/one-to-one/run", json={"reason": "sample", "account_id": aid, "limit": 5}).json()["ok"]
        monkeypatch.setattr(api_server.job_admission, "list_active", lambda: [])
        assert cp.post("/api/v2/one-to-one/run", json={"reason": "all", "account_id": aid, "limit": 0}).json()["ok"]

    def test_it_needs_a_reason(self, cp, monkeypatch):
        aid = _signup(cp)
        self._capture(monkeypatch)
        assert cp.post("/api/v2/one-to-one/run", json={"account_id": aid}).status_code == 422

    def test_another_accounts_ledger_cannot_be_checked(self, cp, monkeypatch):
        aid = _signup(cp)
        self._capture(monkeypatch)
        r = cp.post("/api/v2/one-to-one/run", json={"reason": "not mine", "account_id": aid + 5})
        assert r.status_code == 403


class TestADifferenceIsNotACrash:
    def test_the_command_exits_zero_when_it_found_differences(self, monkeypatch):
        import auth as auth_mod
        import db as db_mod
        import verify_sample as V
        monkeypatch.setattr(auth_mod, "AuthManager", lambda settings: object())
        monkeypatch.setattr(db_mod, "MigrationDB", lambda path: type("D", (), {"close": lambda self: None})())
        monkeypatch.setattr(V, "run_and_save", lambda *a, **k: {"verdict": "DIFFERENCES"})
        assert V.main([]) == 0, "run_watch opens a 'crashed' incident for any non-zero exit"


class TestCheckOnlyAndThePolicy:
    def test_a_check_only_run_carries_no_repair(self, cp, monkeypatch):
        aid = _signup(cp)
        seen = {}
        monkeypatch.setattr(api_server, "_run_admitted",
                            lambda argv, aid, name, env=None: (seen.update(argv=argv) or (True, "started")))
        cp.post("/api/v2/one-to-one/run", json={"reason": "first pass", "account_id": aid, "repair": False})
        assert "--repair-after-user" not in seen["argv"]
        cp.post("/api/v2/one-to-one/run", json={"reason": "fix it", "account_id": aid})
        assert "--repair-after-user" in seen["argv"] and "--repair-requested" not in seen["argv"]
        # Asked for by name: repairs even while automatic repair is paused (VM campaign, 28 Nov 2026).
        cp.post("/api/v2/one-to-one/run", json={"reason": "fix these", "account_id": aid, "repair": True})
        assert "--repair-requested" in seen["argv"]

    def test_repairs_can_be_paused_and_resumed(self, cp, monkeypatch):
        aid = _signup(cp)
        monkeypatch.setattr(api_server, "_account_db_path", lambda a: cp.ledger.path)
        assert cp.get("/api/v2/repair-policy", params={"account_id": aid}).json()["enabled"] is False
        r = cp.post("/api/v2/repair-policy", json={"reason": "resume", "account_id": aid, "enabled": True})
        assert r.json()["ok"] is True
        assert cp.get("/api/v2/repair-policy", params={"account_id": aid}).json()["enabled"] is True
        cp.post("/api/v2/repair-policy", json={"reason": "benchmark", "account_id": aid, "enabled": False})
        assert cp.get("/api/v2/repair-policy", params={"account_id": aid}).json()["enabled"] is False
        assert cp.get("/api/v2/repair-policy", params={"account_id": aid + 5}).status_code == 403

    def test_a_persons_pause_outlives_the_next_catch_up(self, cp, monkeypatch):
        """Lesson 288: the check after each catch-up switched repairs on again, whoever had paused them, and the run's own
        repair never asked."""
        import verification_repairs
        aid, repaired = _signup(cp), []
        monkeypatch.setattr(api_server, "_account_db_path", lambda a: cp.ledger.path)
        monkeypatch.setattr(api_server, "_run_admitted", lambda *a, **k: (True, "started"))
        monkeypatch.setattr(api_server, "_start_repair", lambda a, **k: repaired.append(a) or (True, "started"))

        def says(enabled):
            assert cp.post("/api/v2/repair-policy", json={"reason": "my word", "account_id": aid, "enabled": enabled}).json()["ok"]

        def catch_up():
            """(Did the run repair by itself, are repairs on after it?)"""
            before = len(repaired)
            for kind in ("repair", "verify-after-dms"):
                api_server._follow_on(kind, aid)
            return len(repaired) > before, cp.get("/api/v2/repair-policy", params={"account_id": aid}).json()["enabled"]

        verification_repairs.pause(cp.ledger)      # Bitport's own pause: a check was stopped
        assert catch_up() == (True, True)
        says(False)
        assert catch_up() == (False, False)
        says(True)
        assert catch_up() == (True, True)


class TestKnownIssueUsers:
    def test_it_lists_who_one_kind_affects_and_needs_access(self, cp):
        import json
        import verification_repairs
        aid = _signup(cp)
        verification_repairs.enqueue_findings(cp.ledger, "ann@a.com", {"gmail": {
            "checked": 2, "identical": 1, "differences": [{"source": "s1", "target": "t1",
            "diffs": ["labels added on the target: ['INBOX']"]}], "missing": [], "duplicates": [],
            "notCopied": [], "errors": [], "extras": [], "notes": []}})
        r = cp.get("/api/v2/known-issues/gmail.labels_added/users", params={"account_id": aid}).json()
        assert r["users"] == [{"user": "ann@a.com", "open": 1, "fixed": 0, "lastFixed": None}]
        kinds = {k["id"]: k for k in cp.get("/api/v2/known-issues", params={"account_id": aid}).json()["kinds"]}
        assert kinds["gmail.labels_added"]["openByCategory"] == {"differences": 1}
        assert cp.get("/api/v2/known-issues/gmail.labels_added/users",
                      params={"account_id": aid + 5}).status_code == 403
