"""domain_rename.py: a primary-domain rename of both tenants (account 7: dharan.gov.np ->
old.mdharan.com on the source, new.mdharan.com -> dharan.gov.np on the target). No Google:
the Directory lookup is a fake."""
from __future__ import annotations

import json
import os
import sqlite3
from types import SimpleNamespace

import pytest

import control_plane_db as cpdb
import db
import domain_guard
import domain_rename

SRC, SRC_TO, TGT, TGT_TO = "dharan.gov.np", "old.mdharan.com", "new.mdharan.com", "dharan.gov.np"


@pytest.fixture
def cp(tmp_path, monkeypatch):
    path = str(tmp_path / "cp.db")
    monkeypatch.setenv("CONTROL_PLANE_DB", path)
    cpdb.apply_migrations(path)
    key = tmp_path / "key.json"
    key.write_text("{}")
    ledger = str(tmp_path / "migration.db")
    with cpdb.rw() as c:
        for aid, src, tgt in ((7, SRC, TGT), (8, "other.example", "dest.example")):
            c.execute("INSERT INTO tenant_configs (account_id, side, domain, admin_email, sa_key_path, db_path) "
                      "VALUES (?,?,?,?,?,?)", (aid, "source", src, f"it.department@{src}", str(key),
                                                ledger if aid == 7 else str(tmp_path / "other.db")))
            c.execute("INSERT INTO tenant_configs (account_id, side, domain, admin_email, sa_key_path, db_path) "
                      "VALUES (?,?,?,?,?,?)", (aid, "target", tgt, f"info@{tgt}", str(key),
                                                ledger if aid == 7 else str(tmp_path / "other.db")))
    monkeypatch.setattr(domain_rename.job_admission, "list_active", lambda: [])
    domain_guard.forget_renames()
    yield SimpleNamespace(ledger=ledger, tmp=tmp_path)
    domain_guard.forget_renames()


def _ledger(path):
    d = db.MigrationDB(path)
    d.close()
    c = sqlite3.connect(path)
    c.executescript(f"""
        INSERT INTO ledger_pair VALUES (1, '{SRC}', '{TGT}', 'x');
        INSERT INTO identity_map (source_email, target_email, status, notes) VALUES
            ('ward1@{SRC}', 'ward1@{TGT}', 'DONE', NULL),
            ('Ward2@Dharan.gov.np', 'ward2@{TGT}', 'FAILED', 'acceptance: failed -- open findings');
        INSERT INTO id_mapping (source_user, source_id, target_id, type) VALUES ('ward1@{SRC}', 'a', 'b', 'file');
        INSERT INTO audit_log (source_user, item_id, item_type, status, error_message) VALUES
            ('ward1@{SRC}', 'a', 'acl', 'SUCCESS',
             '{{"grantee": "ward2@{SRC}", "as": "ward2@{TGT}", "other": "x@ward.{SRC}", "far": "y@{SRC}.example"}}');
        CREATE TABLE extra (domain TEXT, note TEXT, n INTEGER);
        INSERT INTO extra VALUES ('{SRC}', 'shared by ward1@{SRC}.', 5), ('{TGT}', 'to ward1@{TGT}', 6);
    """)
    c.commit()
    c.close()


def _plan():
    return domain_rename.plan(7, {"source": (SRC, SRC_TO), "target": (TGT, TGT_TO)}, "tests")


def _rows(path, sql):
    with sqlite3.connect(path) as c:
        return c.execute(sql).fetchall()


# -- plan / status -----------------------------------------------------------------------
def test_plan_records_both_sides_and_protects_the_new_source_name(cp):
    got = _plan()
    assert [(p["side"], p["from_domain"], p["to_domain"], p["admin_local"]) for p in got] == [
        ("source", SRC, SRC_TO, "it.department"), ("target", TGT, TGT_TO, "info")]
    assert _rows(os.environ["CONTROL_PLANE_DB"], f"SELECT 1 FROM source_domain_protections WHERE domain='{SRC_TO}'")
    with pytest.raises(ValueError, match="already"):
        _plan()
    with pytest.raises(sqlite3.DatabaseError):      # kept for good
        with cpdb.rw() as c:
            c.execute("DELETE FROM domain_renames")


def test_plan_refuses_a_from_the_account_is_not_configured_with(cp):
    with pytest.raises(ValueError, match="configured"):
        domain_rename.plan(7, {"source": ("elsewhere.org", SRC_TO)}, "tests")


# -- detect ------------------------------------------------------------------------------
class Directory:
    """users.get as `subject`: who may sign in, and what each address reads as."""

    def __init__(self, users: dict, signable: set):
        self.users, self.signable = users, signable

    def __call__(self, key, subject, user_key):
        if subject not in self.signable:
            raise RuntimeError("invalid_grant")
        return self.users.get(user_key)


def _u(primary, cust):
    return {"primaryEmail": primary, "customerId": cust}


BEFORE = Directory({f"it.department@{SRC}": _u(f"it.department@{SRC}", "C_SRC"),
                    f"info@{TGT}": _u(f"info@{TGT}", "C_TGT"),
                    # dharan's own info@ exists in the SOURCE tenant: not the target renamed
                    f"info@{SRC}": _u(f"info@{SRC}", "C_SRC")},
                   {f"it.department@{SRC}", f"info@{TGT}", f"info@{SRC}"})
AFTER = Directory({f"it.department@{SRC_TO}": _u(f"it.department@{SRC_TO}", "C_SRC"),
                   f"info@{TGT_TO}": _u(f"info@{TGT_TO}", "C_TGT"),
                   f"info@{TGT}": _u(f"info@{TGT_TO}", "C_TGT")},       # old target name kept as an alias
                  {f"it.department@{SRC_TO}", f"info@{TGT_TO}"})


def test_detect_pending_then_renamed(cp):
    _plan()
    got = domain_rename.detect(7, BEFORE)
    assert {s: v["state"] for s, v in got.items()} == {"source": "pending", "target": "pending"}
    assert {p["customer_id"] for p in domain_rename.plans(7)} == {"C_SRC", "C_TGT"}
    got = domain_rename.detect(7, AFTER)
    assert {s: v["state"] for s, v in got.items()} == {"source": "renamed", "target": "renamed"}


def test_detect_never_guesses(cp):
    _plan()
    domain_rename.detect(7, BEFORE)
    broken = Directory({}, set())
    assert {v["state"] for v in domain_rename.detect(7, broken).values()} == {"unknown"}

    def boom(key, subject, user_key):
        if user_key.startswith("info@") and subject == user_key == f"info@{TGT_TO}":
            return _u(f"info@{TGT_TO}", "C_TGT")
        raise RuntimeError("503")
    assert domain_rename.detect(7, boom)["target"]["state"] == "unknown"   # old address unreadable


def test_detect_without_a_tenant_id_never_reads_renamed(cp):
    _plan()                                     # never seen while pending
    assert {v["state"] for v in domain_rename.detect(7, AFTER).values()} == {"unknown"}


# -- apply -------------------------------------------------------------------------------
def test_apply_rewrites_every_address_source_first_and_restamps_the_pair(cp):
    _ledger(cp.ledger)
    _plan()
    dry = domain_rename.apply(7, dry_run=True)
    assert dry["ok"] and dry["steps"][0]["side"] == "source" and dry["steps"][0]["rows"] >= 5
    assert _rows(cp.ledger, "SELECT source_domain FROM ledger_pair") == [(SRC,)]      # dry: untouched

    res = domain_rename.apply(7)
    assert res["ok"], res
    assert [s["side"] for s in res["steps"]] == ["source", "target"]
    assert os.path.isfile(res["backup"])
    assert _rows(res["backup"], "SELECT source_domain, target_domain FROM ledger_pair") == [(SRC, TGT)]
    assert _rows(cp.ledger, "SELECT source_domain, target_domain FROM ledger_pair") == [(SRC_TO, TGT_TO)]
    assert sorted(_rows(cp.ledger, "SELECT source_email, target_email FROM identity_map")) == [
        (f"Ward2@{SRC_TO}", f"ward2@{TGT_TO}"), (f"ward1@{SRC_TO}", f"ward1@{TGT_TO}")]
    assert _rows(cp.ledger, "SELECT source_user FROM id_mapping") == [(f"ward1@{SRC_TO}",)]
    (detail,), = _rows(cp.ledger, "SELECT error_message FROM audit_log")
    assert json.loads(detail) == {"grantee": f"ward2@{SRC_TO}", "as": f"ward2@{TGT_TO}",
                                  "other": f"x@ward.{SRC}", "far": f"y@{SRC}.example"}
    assert _rows(cp.ledger, "SELECT domain, note, n FROM extra ORDER BY n") == [
        (SRC_TO, f"shared by ward1@{SRC_TO}.", 5), (TGT_TO, f"to ward1@{TGT_TO}", 6)]
    # the config follows, and the pair claim resumes this ledger instead of archiving it
    cfg = domain_rename._configs(7)
    assert (cfg["source"]["domain"], cfg["source"]["admin_email"]) == (SRC_TO, f"it.department@{SRC_TO}")
    assert (cfg["target"]["domain"], cfg["target"]["admin_email"]) == (TGT_TO, f"info@{TGT_TO}")
    assert db.claim_for_pair(cp.ledger, SRC_TO, TGT_TO) is None
    assert _rows(cp.ledger, "SELECT COUNT(*) FROM identity_map") == [(2,)]
    assert all(p["applied_at"] for p in domain_rename.plans(7))
    # and never twice: the target's dharan.gov.np rows must not become old.mdharan.com
    assert not domain_rename.apply(7)["ok"]


def test_apply_target_alone_first_would_merge_and_is_refused(cp):
    """Proof of the order: rename the target to dharan.gov.np while the source's dharan.gov.np
    rows are still there and two tenants' rows would merge -- refused, nothing written."""
    _ledger(cp.ledger)
    domain_rename.plan(7, {"target": (TGT, TGT_TO)}, "tests")
    res = domain_rename.apply(7)
    assert not res["ok"] and "merge" in res["detail"]
    assert _rows(cp.ledger, "SELECT target_email FROM identity_map ORDER BY 1") == [
        (f"ward1@{TGT}",), (f"ward2@{TGT}",)]
    assert domain_rename._configs(7)["target"]["domain"] == TGT
    assert res["backup"] == "" and not list(cp.tmp.glob("*.pre-rename-*"))      # nothing changed: no copy to keep (lesson 196)


def test_apply_refuses_while_a_job_runs(cp, monkeypatch):
    _ledger(cp.ledger)
    _plan()
    monkeypatch.setattr(domain_rename.job_admission, "list_active",
                        lambda: [{"account_id": 7, "pid": 999999, "job_name": "migrate"}])
    res = domain_rename.apply(7)
    assert not res["ok"] and "running" in res["detail"]
    assert _rows(cp.ledger, "SELECT source_domain FROM ledger_pair") == [(SRC,)]


def test_apply_waits_out_the_apis_repair_thread_and_holds_the_account(cp, monkeypatch):
    """A repair thread is on no admission list; its open repair_runs row is. And while the
    ledger is rewritten the account is held, so a verification cannot start beside it."""
    _ledger(cp.ledger)
    _plan()
    with sqlite3.connect(cp.ledger) as c:
        c.execute("INSERT INTO repair_runs(started_at) VALUES('x')")
    res = domain_rename.apply(7)
    assert not res["ok"] and "repair" in res["detail"]
    with sqlite3.connect(cp.ledger) as c:
        c.execute("UPDATE repair_runs SET finished_at='y'")
    held = []
    real = domain_rename._commit

    def spy(*a):
        with cpdb.ro() as c:
            held.extend(r[0] for r in c.execute("SELECT job_name FROM active_jobs WHERE account_id=7"))
        return real(*a)
    monkeypatch.setattr(domain_rename, "_commit", spy)
    assert domain_rename.apply(7)["ok"] and held == ["domain-rename"]
    with cpdb.ro() as c:
        assert not c.execute("SELECT 1 FROM active_jobs WHERE account_id=7").fetchone()   # released


# -- protection and the narrow target exception ------------------------------------------
def test_the_renamed_source_is_government_and_never_a_sandbox(cp):
    assert not domain_guard.is_government(SRC_TO)
    _plan()
    assert domain_guard.is_government(SRC_TO)
    assert not domain_guard.is_government(TGT)          # the target's old name is not
    with pytest.raises(ValueError, match="government"):
        domain_guard.revoke(SRC_TO, "tests", "trying")
    assert "government" in domain_guard.refuse_reason(SRC_TO, "Seeding")


def test_target_writes_allowed_for_this_migration_only(cp):
    _ledger(cp.ledger)
    _plan()
    assert domain_guard.source_refuse_reason(TGT_TO, SRC_TO)      # planned, not applied: still refused
    assert domain_rename.apply(7)["ok"]
    domain_guard.require_not_source(TGT_TO, SRC_TO)               # account 7's own run
    for src in ("", "other.example", SRC, TGT):                   # anyone else
        assert domain_guard.source_refuse_reason(TGT_TO, src)
    assert domain_guard.source_refuse_reason(SRC_TO, SRC_TO)      # the source itself: never
    assert domain_guard.refuse_reason(TGT_TO)

    from auth import AuthManager
    st = SimpleNamespace(source_domain=SRC_TO, target_domain=TGT_TO, source_admin="", target_admin="")
    with pytest.raises(RuntimeError, match="TARGET_ADMIN"):       # past the guard, to the missing admin
        AuthManager.directory(SimpleNamespace(settings=st), "target", writable=True)
    st.source_domain = "other.example"
    with pytest.raises(ValueError, match="government"):
        AuthManager.directory(SimpleNamespace(settings=st), "target", writable=True)


# -- every destructive tool still refuses the renamed target ------------------------------
@pytest.fixture
def applied(cp):
    _ledger(cp.ledger)
    _plan()
    assert domain_rename.apply(7)["ok"]
    return SimpleNamespace(source_domain=SRC_TO, target_domain=TGT_TO, source_admin=f"it.department@{SRC_TO}",
                           target_admin=f"info@{TGT_TO}", db_path=cp.ledger, staging_drive_prefix="BP")


def test_reset_target_refuses(applied, monkeypatch):
    import reset_target
    monkeypatch.setenv("SANDBOX_MODE", "true")
    with pytest.raises(SystemExit, match="government"):
        reset_target.assert_sandbox(applied, TGT_TO)
    with pytest.raises(ValueError, match="government"):
        reset_target.reset_one(applied, None, f"ward1@{TGT_TO}")
    with pytest.raises(ValueError, match="government"):
        reset_target.reset_all(applied, None, [f"ward1@{TGT_TO}"], ("drive",), 1)


def test_wipe_target_and_wipe_tenant_refuse(applied, monkeypatch):
    import wipe_tenant
    monkeypatch.setenv("SANDBOX_MODE", "true")
    with pytest.raises(ValueError, match="government"):
        domain_guard.require_wipe_subjects([f"ward1@{TGT_TO}"], SRC_TO)     # wipe_target / wipe_tenant users
    with pytest.raises(ValueError, match="government"):
        wipe_tenant.wipe_groups(None, TGT_TO)


def test_undo_refuses(applied):
    import undo_migration
    with pytest.raises(ValueError, match="government"):
        undo_migration.undo_user(None, None, applied, f"ward1@{SRC_TO}", f"ward1@{TGT_TO}", dry_run=False)


def test_remove_tenant_setup_refuses(applied, monkeypatch):
    import remove_tenant_setup
    monkeypatch.setattr(remove_tenant_setup, "_run", lambda *a, **k: pytest.fail("must not run"))
    with pytest.raises(ValueError, match="government"):
        remove_tenant_setup.remove("target", TGT_TO, f"info@{TGT_TO}", "", 7)


def test_move_back_refuses(applied):
    import move_back
    mb = move_back.MoveBack(None, SimpleNamespace(all_identities=lambda: []), applied)
    assert "government" in mb.refusal({f"ward1@{SRC_TO}"})


def test_wipe_dms_mail_and_seeding_refuse(applied):
    assert "government" in domain_guard.refuse_reason(TGT_TO, "reset")      # wipe_dms_mail
    assert "government" in domain_guard.refuse_reason(TGT_TO, "Seeding")    # webui's target seed
    assert "government" in domain_guard.refuse_reason(SRC_TO, "Seeding")    # seed_sandbox.assert_sandbox


# -- the automatic path ------------------------------------------------------------------
@pytest.fixture
def incidents(monkeypatch):
    seen = []
    import run_watch
    monkeypatch.setattr(run_watch, "open_incident", lambda **kw: seen.append(kw) or (len(seen), True))
    return seen


def test_auto_does_nothing_while_pending_or_unsure(cp, incidents):
    _ledger(cp.ledger)
    _plan()
    called = []
    assert domain_rename.auto_step(7, lookup=BEFORE, apply_fn=lambda *a, **k: called.append(1))["state"] == "pending"
    assert not incidents
    one_sided = Directory({**AFTER.users, f"info@{TGT}": _u(f"info@{TGT}", "C_TGT")},
                          AFTER.signable | {f"info@{TGT}"})
    one_sided.users.pop(f"info@{TGT_TO}")
    r = domain_rename.auto_step(7, lookup=one_sided, apply_fn=lambda *a, **k: called.append(1))
    assert r["state"] == "waiting" and {s["state"] for s in r["sides"].values()} == {"renamed", "pending"}
    assert domain_rename.auto_step(7, lookup=Directory({}, set()),
                                   apply_fn=lambda *a, **k: called.append(1))["state"] == "waiting"
    assert not called and [i["fingerprint"] for i in incidents] == ["domain-rename:7:unsure"] * 2
    assert _rows(cp.ledger, "SELECT source_domain FROM ledger_pair") == [(SRC,)]


def test_auto_says_nothing_when_google_cannot_be_reached_and_closes_unsure_once_pending(cp, incidents, monkeypatch):
    """dharan, 24-26 Nov 2026: three "seen on one side only, or not readable" incidents, each a DNS failure or a
    timeout on both sides -- no rename at all -- and nothing ever closed them."""
    import run_watch
    _ledger(cp.ledger)
    _plan()

    def offline(key, subject, user_key):
        raise OSError("Unable to find the server at oauth2.googleapis.com")
    r = domain_rename.auto_step(7, lookup=offline, apply_fn=lambda *a, **k: 1 / 0)
    assert r["state"] == "unreachable" and not incidents
    with cpdb.rw() as c:
        c.execute("INSERT INTO incidents (kind, severity, status, title, summary, account_id, job_name, fingerprint, "
                  "opened_at, last_seen_at) VALUES ('domain_rename','warn','open','t','s',7,'domain-rename',"
                  "'domain-rename:7:unsure','2026-11-26T00:00:00Z','2026-11-26T00:00:00Z')")
    closed = []
    monkeypatch.setattr(run_watch, "resolve", lambda i, why: closed.append((i, why)))
    assert domain_rename.auto_step(7, lookup=BEFORE)["state"] == "pending"
    assert len(closed) == 1 and "still pending" in closed[0][1] and not incidents


def test_auto_applies_rebaselines_and_owes_one_final_delta(cp, incidents, monkeypatch):
    _ledger(cp.ledger)
    _plan()
    domain_rename.detect(7, BEFORE)
    based = []
    r = domain_rename.auto_step(7, lookup=AFTER, baseline=based.append)
    assert r["state"] == "applied" and based == [7]
    assert "resume" not in r                # the final Delta replaces "pick the work up"
    (owed,) = domain_rename.final_runs_owed()
    assert owed["accountId"] == 7 and owed["repairsPaused"] is True and 1 <= owed["days"] <= 90
    assert [i["fingerprint"].rsplit(":", 1)[1] for i in incidents] == ["detected", "applied"]
    with sqlite3.connect(cp.ledger) as c:
        c.execute(f"UPDATE identity_map SET status='INTERRUPTED' WHERE source_email='ward1@{SRC_TO}'")
    assert domain_rename.accounts_pending() == []


def test_auto_reports_a_failed_apply(cp, incidents):
    _plan()
    domain_rename.detect(7, BEFORE)
    r = domain_rename.auto_step(7, lookup=AFTER, apply_fn=lambda *a, **k: {"ok": False, "detail": "jobs still running"})
    assert r["state"] == "failed" and incidents[-1]["fingerprint"] == "domain-rename:7:failed"


def test_the_cli_prints_json_the_api_can_read(cp):
    """api_server._domain_rename_apply_child parses the CLI's stdout."""
    import subprocess
    import sys
    _ledger(cp.ledger)
    _plan()
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    p = subprocess.run([sys.executable, os.path.join(here, "domain_rename.py"), "apply", "--account-id", "7",
                        "--dry-run"], cwd=here, capture_output=True, text=True, env=dict(os.environ))
    got = json.loads(p.stdout)
    assert p.returncode == 0 and got["dryRun"] and got["steps"][0]["side"] == "source"


# -- watch: a switch nobody recorded (designzgenius, 17 Dec 2026) ---------------------------
GONE = "invalid_grant: Invalid email or User ID"


class IdDirectory:
    """Like Directory, but each person has a permanent id that also signs in, and Google's own
    refusal text for a subject that no longer exists."""

    def __init__(self, people: dict):      # {address it resolves as: (primary, customer, id)}
        self.people = people

    def __call__(self, key, subject, user_key):
        ids = {p[2]: p for p in self.people.values()}
        if subject not in self.people and subject not in ids:
            raise RuntimeError(GONE)
        p = self.people.get(user_key) or ids.get(user_key)
        return {"id": p[2], "primaryEmail": p[0], "customerId": p[1]} if p else None


S_ADMIN, T_ADMIN = f"it.department@{SRC}", f"info@{TGT}"
HEALTHY = IdDirectory({S_ADMIN: (S_ADMIN, "C_SRC", "111"), T_ADMIN: (T_ADMIN, "C_TGT", "222")})


def test_watch_records_each_admins_id_while_healthy_and_plans_nothing(cp, incidents):
    got = domain_rename.watch(7, HEALTHY)
    assert {s: v["state"] for s, v in got.items()} == {"source": "ok", "target": "ok"}
    seen = json.load(open(os.path.join(os.path.dirname(cp.ledger), domain_rename.WATCH_FILE)))
    assert seen["source"] == {"email": S_ADMIN, "id": "111", "customerId": "C_SRC"}
    assert seen["target"]["id"] == "222"
    assert not domain_rename.plans(7) and not incidents


def test_watch_finds_a_source_that_dropped_its_domain_by_the_admins_id(cp, incidents):
    domain_rename.watch(7, HEALTHY)
    # the source tenant gave dharan.gov.np away: its old address is refused, its id still signs in
    moved = IdDirectory({f"it.department@{SRC_TO}": (f"it.department@{SRC_TO}", "C_SRC", "111"),
                         T_ADMIN: (T_ADMIN, "C_TGT", "222")})
    got = domain_rename.watch(7, moved)
    assert got["source"]["state"] == "switched" and got["source"]["to"] == SRC_TO
    assert got["target"]["state"] == "ok"
    (p,) = domain_rename.plans(7, pending_only=True)
    assert (p["side"], p["from_domain"], p["to_domain"], p["customer_id"]) == ("source", SRC, SRC_TO, "C_SRC")
    assert [i["title"] for i in incidents] == ["Domain switch detected"]
    # the existing sweep can now prove it: the new name is this tenant's, the old one is gone
    state, _ = domain_rename.side_state(p, "key", moved)
    assert state == "renamed"
    assert domain_rename.watch(7, moved) == {"state": "planned"}       # one plan at a time


def test_watch_finds_a_target_rename_through_its_old_address(cp, incidents):
    domain_rename.watch(7, HEALTHY)
    to = "mail.mdharan.com"                       # not the source's own: a domain is never in two Workspaces at once
    renamed = IdDirectory({S_ADMIN: (S_ADMIN, "C_SRC", "111"),
                           T_ADMIN: (f"info@{to}", "C_TGT", "222"),        # old name now an alias
                           f"info@{to}": (f"info@{to}", "C_TGT", "222")})
    got = domain_rename.watch(7, renamed)
    assert got["target"] == {"state": "switched", "to": to, "detail": f"{T_ADMIN} is now info@{to}"}
    assert [(p["side"], p["to_domain"], p["customer_id"]) for p in domain_rename.plans(7)] == [("target", to, "C_TGT")]


def test_watch_an_admin_gone_with_no_recorded_id_is_an_error_not_a_guess(cp, incidents):
    gone = IdDirectory({T_ADMIN: (T_ADMIN, "C_TGT", "222")})            # never seen healthy
    got = domain_rename.watch(7, gone)
    assert got["source"]["state"] == "lost"
    assert not domain_rename.plans(7)
    (i,) = incidents
    assert i["severity"] == "error" and "domain_rename.py plan --account-id 7 --source" in i["summary"]


def test_watch_never_follows_an_id_into_another_customer_or_another_name(cp, incidents):
    domain_rename.watch(7, HEALTHY)
    other = IdDirectory({f"it.department@{SRC_TO}": (f"it.department@{SRC_TO}", "C_OTHER", "111"),
                         T_ADMIN: (T_ADMIN, "C_TGT", "222")})
    assert domain_rename.watch(7, other)["source"]["state"] == "lost"
    renamed_person = IdDirectory({f"someone@{SRC_TO}": (f"someone@{SRC_TO}", "C_SRC", "111"),
                                  T_ADMIN: (T_ADMIN, "C_TGT", "222")})
    assert domain_rename.watch(7, renamed_person)["source"]["state"] == "unknown"
    assert not domain_rename.plans(7)


def _both_at_once(source_ids=True):
    """Both halves between two looks: the old admin's address is somebody's in the new Workspace by now, and Google refuses
    this side's key there with another answer than for an address that is gone."""
    after = _people(source=SRC_TO, target=TGT_TO)

    def look(key, subject, user_key):
        if subject == S_ADMIN or (subject == "111" and not source_ids):
            raise RuntimeError("unauthorized_client: Client is unauthorized to retrieve access tokens using this method")
        return after(key, subject, user_key)
    return look


def test_a_switch_whose_halves_fall_between_two_looks_is_followed_by_the_admins_id(cp, incidents):
    """gorkhatweed, 17-25 Dec 2026: the new side was recorded alone, and refused as a merge 734 times."""
    _ledger(cp.ledger)
    domain_rename.watch(7, _people())
    look = _both_at_once()
    assert {s: v["state"] for s, v in domain_rename.watch(7, look).items()} == {"source": "switched", "target": "switched"}
    assert domain_rename.auto_step(7, lookup=look)["state"] == "applied"
    assert _rows(cp.ledger, "SELECT source_domain, target_domain FROM ledger_pair") == [(SRC_TO, TGT_TO)]


def test_the_new_side_is_never_recorded_alone_on_the_old_ones_domain(cp, incidents):
    domain_rename.watch(7, _people())
    got = domain_rename.watch(7, _both_at_once(source_ids=False))
    assert got["source"]["state"] == "lost" and not domain_rename.plans(7)
    assert f"--source {SRC}:NEW_DOMAIN --target {TGT}:{TGT_TO}" in incidents[-1]["summary"]
    incidents.clear()

    def offline(key, subject, user_key):
        if subject == S_ADMIN:
            raise OSError("Unable to find the server at oauth2.googleapis.com")
        return _both_at_once()(key, subject, user_key)
    domain_rename.watch(7, offline)
    assert not domain_rename.plans(7) and not incidents              # says nothing, the next look decides


def test_watch_ignores_a_network_failure(cp, incidents):
    def down(key, subject, user_key):
        raise RuntimeError("Unable to find the server at oauth2.googleapis.com")
    got = domain_rename.watch(7, down)
    assert {v["state"] for v in got.values()} == {"unreachable"} and not incidents and not domain_rename.plans(7)


def test_watch_holds_a_target_rename_onto_a_lost_sources_old_name(cp, incidents):
    # designzgenius: the source dropped its domain (no id ever recorded), then the target took it
    domain_rename.watch(7, IdDirectory({T_ADMIN: (T_ADMIN, "C_TGT", "222")}))
    took = IdDirectory({T_ADMIN: (f"info@{TGT_TO}", "C_TGT", "222"), f"info@{TGT_TO}": (f"info@{TGT_TO}", "C_TGT", "222")})
    got = domain_rename.watch(7, took)
    assert got["source"]["state"] == "lost" and got["target"]["state"] == "switched"
    assert not domain_rename.plans(7)                                   # nothing applied alone
    summary = incidents[-1]["summary"]
    assert f"--source {SRC}:NEW_DOMAIN --target {TGT}:{TGT_TO}" in summary


# -- a switch in two halves: the old Workspace gives the domain up, the new one takes it later (lesson 206) ------
def _people(source=None, target=None, *, old="", new=""):
    """Both Workspaces with ward1@ and ward2@ beside the admins: `source`/`target` is where a side has moved to, `old`/
    `new` who there has not been renamed yet."""
    out = {}
    for side, cust, ids, late, (frm, to) in (("it.department", "C_SRC", "1", old, (SRC, source)),
                                             ("info", "C_TGT", "2", new, (TGT, target))):
        for n, who in enumerate((side, "ward1", "ward2")):
            now = f"{who}@{to if to and who not in late.split() else frm}"
            out[now] = (now, cust, ids * 3 if not n else f"{ids}{n}")
            if side == "info" and now != f"{who}@{frm}":
                out[f"{who}@{frm}"] = out[now]            # Google keeps the old address as an alias
    return IdDirectory(out)


def test_the_second_half_of_a_switch_goes_through_after_notes_that_quote_the_domain(cp, incidents):
    """infinex, rehearsed 29 Dec 2026: after the first half the last catch-up wrote notes that mention the domain (old
    mail keeps its sender), and the second half was refused as a merge of two tenants' rows, every ten minutes."""
    _ledger(cp.ledger)
    domain_rename.watch(7, _people())
    given_up = _people(source=SRC_TO)
    domain_rename.watch(7, given_up)
    assert domain_rename.auto_step(7, lookup=given_up)["state"] == "applied"
    (owed,) = domain_rename.final_runs_owed()
    domain_rename.final_run_started(owed, True, "ran between the halves")
    with sqlite3.connect(cp.ledger) as c:
        c.executemany("INSERT INTO audit_log (source_user, item_id, item_type, status, error_message) VALUES (?,?,?,?,?)", [
            (f"ward1@{SRC_TO}", f"boss@{SRC}", "forwarding", "FAILED", f"boss@{SRC} did not confirm"),
            (f"ward1@{SRC_TO}", f"boss@{TGT}", "forwarding", "SUCCESS", None)])       # the same address, both names
        c.execute("UPDATE extra SET note=? WHERE n=5", (f'{{"from": "ward1@{SRC}"}}',))
    taken = _people(source=SRC_TO, target=TGT_TO)
    domain_rename.watch(7, taken)
    r = domain_rename.auto_step(7, lookup=taken)
    assert r["state"] == "applied", r
    assert _rows(cp.ledger, "SELECT source_domain, target_domain FROM ledger_pair") == [(SRC_TO, TGT_TO)]
    assert sorted(_rows(cp.ledger, "SELECT lower(source_email), target_email FROM identity_map")) == [
        (f"ward1@{SRC_TO}", f"ward1@{TGT_TO}"), (f"ward2@{SRC_TO}", f"ward2@{TGT_TO}")]
    assert _rows(cp.ledger, "SELECT item_id FROM audit_log WHERE item_type='forwarding'") == [(f"boss@{TGT_TO}",)]
    assert _rows(cp.ledger, "SELECT note FROM extra WHERE n=5") == [(f'{{"from": "ward1@{SRC}"}}',)]   # still who wrote it
    assert len(domain_rename.final_runs_owed()) == 1             # and the last catch-up is owed once more


def test_a_switch_waits_until_everyone_has_their_new_address(cp, monkeypatch):
    """Google renames each person by themselves, after the admin. Applied in between, the last catch-up looked for
    accounts that did not exist yet and made a second one for each person."""
    import run_watch
    monkeypatch.setattr(run_watch.notify, "send", lambda *a, **k: None)
    monkeypatch.setattr(run_watch, "INCIDENT_DIR", str(cp.tmp / "incidents"))
    monkeypatch.setattr(run_watch, "_feed", lambda line: None)
    _ledger(cp.ledger)
    domain_rename.watch(7, _people())
    nobody = _people(source=SRC_TO, target=TGT_TO, old="ward1", new="ward1 ward2")
    domain_rename.watch(7, nobody)
    r = domain_rename.auto_step(7, lookup=nobody, apply_fn=lambda *a, **k: 1 / 0)
    assert r["state"] == "waiting" and {s["state"] for s in r["sides"].values()} == {"moving"}
    (notice,) = [i for i in run_watch.list_incidents("open", account_id=7) if i["fingerprint"].endswith(":people")]
    assert (f"In the old Workspace: ward1@{SRC}. Give each of them their address on {SRC_TO} there" in notice["summary"]
            and f"In the new Workspace: ward1@{TGT}, ward2@{TGT}. Give each of them their address on {TGT_TO} there"
            in notice["summary"])
    one = _people(source=SRC_TO, target=TGT_TO, new="ward2")
    assert domain_rename.auto_step(7, lookup=one, apply_fn=lambda *a, **k: 1 / 0)["state"] == "waiting"
    assert "ward1@" not in run_watch.get_incident(notice["id"])["summary"]                # the notice follows
    assert _rows(cp.ledger, "SELECT source_domain FROM ledger_pair") == [(SRC,)]
    done = _people(source=SRC_TO, target=TGT_TO)
    assert domain_rename.auto_step(7, lookup=done)["state"] == "applied"
    assert run_watch.get_incident(notice["id"])["status"] == "resolved"


# -- the last run after a switch (operator, 17 Dec 2026) ------------------------------------
def test_a_hand_applied_switch_owes_the_final_delta_and_pauses_repairs(cp, incidents):
    import verification_repairs
    _ledger(cp.ledger)
    _plan()
    domain_rename.detect(7, BEFORE)
    res = domain_rename.apply(7, by="operator")
    assert res["ok"] and res["finalRun"]["repairsPaused"] is True
    d = db.MigrationDB(cp.ledger)
    try:
        assert not verification_repairs.enabled(d)
    finally:
        d.close()
    (owed,) = domain_rename.final_runs_owed()
    domain_rename.final_run_started(owed, False, "slot busy")
    assert domain_rename.final_runs_owed()                       # still owed: tried again next sweep
    domain_rename.final_run_started(owed, True, "delta admitted")
    assert domain_rename.final_runs_owed() == []                 # one run, then nothing more
    assert [i["fingerprint"].rsplit(":", 1)[1] for i in incidents] == ["final-run-not-started", "final-run"]


def test_final_run_window_reaches_back_to_the_last_recorded_item(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    path = str(tmp_path / "m.db")
    db.MigrationDB(path).close()
    with sqlite3.connect(path) as c:
        c.execute("INSERT INTO audit_log (source_user, item_id, item_type, status, timestamp) "
                  "VALUES ('a@x', 'i', 'file', 'SUCCESS', '2026-12-10T08:00:00Z')")
    now = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)
    assert domain_rename.final_run_days(path, 9399, now) == 9          # 7 days back, plus a day, plus the day begun
    assert domain_rename.final_run_days(str(tmp_path / "none.db"), 9399, now) == 7
    # A repair's row from yesterday is not a mail read (lesson 155): the last full run decides once one is recorded.
    import run_watch
    monkeypatch.setattr(run_watch, "last_full_run", lambda aid: datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc))
    assert domain_rename.final_run_days(path, 9399, now) == 12


def test_the_sweep_starts_each_owed_final_delta_once(monkeypatch):
    pytest.importorskip("fastapi")
    import asyncio
    import api_server
    from fastapi.responses import JSONResponse
    owed = {"accountId": 11, "dbPath": "/x/migration.db", "days": 9}
    asked, said = [], []
    monkeypatch.setattr(domain_rename, "watched_accounts", lambda: [])
    monkeypatch.setattr(domain_rename, "accounts_pending", lambda: [])
    monkeypatch.setattr(domain_rename, "final_runs_owed", lambda: [owed])
    monkeypatch.setattr(domain_rename, "final_run_started", lambda o, ok, detail: said.append((o["accountId"], ok)))

    async def fake_delta(body, op):
        asked.append((body.account_id, body.days, body.services, op.account_id, body.final))
        return JSONResponse({"ok": True, "detail": "admitted"})
    monkeypatch.setattr(api_server, "migrate_delta", fake_delta)
    asyncio.run(api_server._domain_rename_sweep())
    assert asked == [(11, 9, ["all"], 11, True)] and said == [(11, True)]


def test_an_approved_account_is_not_watched_for_renames(cp):
    """Account 2 (gorkhatweed), finished and switched: the watch reran rename jobs that could not apply."""
    import lifecycle
    assert domain_rename.watched_accounts() == [7, 8]
    lifecycle.approve(8, "operator")
    assert domain_rename.watched_accounts() == [7]


def test_an_approved_account_has_no_pending_rename_stepped_and_no_final_delta_owed(cp, incidents):
    """Account 2: its rename, planned before the approval, was retried and failed after it (25 Dec 2026)."""
    import lifecycle
    _ledger(cp.ledger)
    _plan()
    assert domain_rename.accounts_pending() == [7]
    lifecycle.approve(7, "operator")
    assert domain_rename.accounts_pending() == []
    lifecycle.undo(7)
    domain_rename.detect(7, BEFORE)
    assert domain_rename.apply(7, by="operator")["ok"] and domain_rename.final_runs_owed()
    lifecycle.approve(7, "operator")
    assert domain_rename.final_runs_owed() == []                 # a closed migration gets no Delta


# -- without an administrator in the old Workspace (lesson 283) ------------------------------------------------------------
ANN, BEN = f"ann@{SRC}", f"ben@{SRC}"


@pytest.fixture
def alone(cp, monkeypatch, incidents):
    """Account 7, where each person signed in for themselves. `said` is what Google answers of each sign-in (user_signin.tried);
    the new Workspace's administrator was seen once before anything happened."""
    import oauth_store
    import user_signin
    (cp.tmp / "user-oauth-client.json").write_text("{}")
    with cpdb.rw() as c:
        c.execute("UPDATE tenant_configs SET admin_email=NULL, sa_key_path=NULL WHERE account_id=7 AND side='source'")
    _ledger(cp.ledger)
    cp.said, cp.kept, cp.incidents = {ANN: ("", ANN), BEN: ("", BEN)}, str(cp.tmp / "user-tokens"), incidents
    for who in cp.said:
        oauth_store.save_user(cp.kept, who, {"refresh_token": who, "account": who})

    def tried(settings):
        for who, (bad, _) in cp.said.items():
            if bad is not None and who in {*oauth_store.signed_in(cp.kept), *oauth_store.signed_in(cp.kept, oauth_store.REFUSED)}:
                oauth_store.set_aside(cp.kept, who, bool(bad))
        return dict(cp.said)
    monkeypatch.setattr(user_signin, "tried", tried)
    cp.signed_in = lambda ending=".json": oauth_store.signed_in(cp.kept, ending)
    domain_rename.watch(7, HEALTHY)
    return cp


AGAIN = ("their sign-in link, again", "invalid_grant")


@pytest.mark.parametrize("said, state, to", [
    ({ANN: ("", f"ann@{SRC_TO}"), BEN: ("", BEN)}, "ok", None),                       # people are renamed one by one
    ({ANN: ("", f"ann@{SRC_TO}"), BEN: AGAIN}, "switched", SRC_TO),
    ({ANN: ("", f"ann@{SRC_TO}"), BEN: (None, "503")}, "unreachable", None),          # Google did not say of somebody: no guess
    ({ANN: AGAIN, BEN: AGAIN}, "ended", None),                                        # and the domain is not the new side's
], ids=["half of them", "everybody", "not said", "nobody"])
def test_the_sign_ins_say_when_the_old_workspace_has_switched(alone, said, state, to):
    alone.said = said
    got = domain_rename.watch(7, HEALTHY)
    assert (got["source"]["state"], got["source"]["to"], got["target"]["state"]) == (state, to, "ok")
    assert [(p["side"], p["to_domain"]) for p in domain_rename.plans(7)] == ([("source", to)] if to else [])
    if to:
        assert domain_rename.detect(7, HEALTHY)["source"]["state"] == "renamed"
        alone.said = {ANN: ("", f"ann@{SRC_TO}"), BEN: ("", BEN)}                     # his works again, and he is still there
        assert domain_rename.detect(7, HEALTHY)["source"]["state"] == "moving"
        alone.said = {ANN: (None, "503")}
        assert domain_rename.detect(7, HEALTHY)["source"]["state"] == "unreachable"


def test_nobody_has_signed_in_yet_is_no_switch(alone):
    import shutil
    shutil.rmtree(alone.kept)
    alone.said = {}
    assert domain_rename.watch(7, HEALTHY)["source"]["state"] == "unknown" and not domain_rename.plans(7)


def test_a_switch_is_applied_without_an_administrator_and_the_sign_ins_go_by_the_new_addresses(alone):
    alone.said = {ANN: ("", f"ann@{SRC_TO}"), BEN: AGAIN}
    domain_rename.watch(7, HEALTHY)
    alone.said = {ANN: ("", f"ann@{SRC_TO}"), BEN: AGAIN}
    assert domain_rename.auto_step(7, lookup=HEALTHY)["state"] == "applied"
    assert alone.signed_in() == [f"ann@{SRC_TO}"] and alone.signed_in(".refused") == [f"ben@{SRC_TO}"]
    with cpdb.ro() as c:
        assert [tuple(r) for r in c.execute("SELECT domain, admin_email FROM tenant_configs WHERE account_id=7 ORDER BY side")] == [
            (SRC_TO, None), (TGT, T_ADMIN)]                                           # nobody became its administrator
    assert os.path.exists(domain_rename._final_path(alone.ledger, 7))                 # one last catch-up, as with an administrator


def test_a_closed_old_workspace_goes_by_our_own_name_and_owes_nothing(alone):
    """Nobody can say what it is called now, and nothing can be fetched any more: the migration ends there."""
    alone.said = {ANN: AGAIN, BEN: AGAIN}
    look = _people(target=TGT_TO)
    got = domain_rename.watch(7, look)
    assert (got["source"]["to"], got["target"]["to"]) == (f"old.{SRC}", TGT_TO)
    assert domain_rename.auto_step(7, lookup=look)["state"] == "applied"
    assert _rows(alone.ledger, "SELECT source_domain, target_domain FROM ledger_pair") == [(f"old.{SRC}", TGT_TO)]
    assert not os.path.exists(domain_rename._final_path(alone.ledger, 7))


def test_only_a_source_without_an_administrator_is_planned_without_one(cp):
    with cpdb.rw() as c:
        c.execute("UPDATE tenant_configs SET admin_email=NULL WHERE account_id=7")
    for renames in ({"source": (SRC, SRC_TO)}, {"target": (TGT, TGT_TO)}):
        with pytest.raises(ValueError, match="is not on"):
            domain_rename.plan(7, renames, "tests")
