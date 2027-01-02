"""readiness: a tenant is ready only when Google says so, asked as that domain's own
admin -- never from setup's result (gorkhatweed.com read "18/18 scopes live" on a key
it refused, checked as another tenant's admin)."""
import json
from types import SimpleNamespace

import pytest

import readiness
import verify_scopes
from tests.fakes import NO_SUCH, http_error

G = "https://www.googleapis.com/auth/"


@pytest.fixture
def tenant(tmp_path, monkeypatch):
    key = tmp_path / "k.json"
    key.write_text(json.dumps({"project_id": "p1", "client_id": "c1"}))
    st = SimpleNamespace(source_domain="a.com", source_admin="info@a.com", source_sa_key=str(key),
                         target_domain="b.com", target_admin="info@b.com", target_sa_key=str(key),
                         db_path=str(tmp_path / "none.db"), dry_run=False)
    monkeypatch.setattr(verify_scopes, "migrate_source_scopes", lambda s: [G + "drive"])
    monkeypatch.setattr(verify_scopes, "required_scopes", lambda s, side: [G + "drive"])
    import separate_credentials
    monkeypatch.setattr(separate_credentials, "seed_scopes", lambda: [G + "drive", G + "gmail.insert"])
    state = {"mints": lambda key, who, scope: True, "call": lambda name: {}}
    monkeypatch.setattr(verify_scopes, "probe_scope",
                        lambda key, who, scope: (state["mints"](key, who, scope), "" if state["mints"](key, who, scope) else "not delegated"))

    def fake_build(api, version, credentials=None, cache_discovery=False):
        name = {"drive": "Drive"}.get(api, api)

        class Req:
            def execute(self):
                return state["call"](name)

        return SimpleNamespace(about=lambda: SimpleNamespace(get=lambda **k: Req()))
    import googleapiclient.discovery as disc
    monkeypatch.setattr(disc, "build", fake_build)
    monkeypatch.setattr(readiness, "_creds", lambda *a: None)
    monkeypatch.setattr(readiness, "_own_project", lambda p, d, a=None: readiness._row("own project", True))
    return st, state


def names(out, ok):
    return [r["name"] for r in out["checks"] if r["ok"] is ok]


def test_ready_when_everything_answers(tenant):
    st, _ = tenant
    out = readiness.check(st, "target", "migrate")
    assert out["ready"] is True, out


def test_an_admin_off_the_domain_is_not_ready(tenant):
    st, _ = tenant
    st.source_admin = "info@source.old.com"
    out = readiness.check(st, "source", "migrate")
    assert out["ready"] is False and names(out, False) == ["configured"]


def test_a_scope_that_does_not_mint_is_not_ready(tenant):
    st, state = tenant
    state["mints"] = lambda key, who, scope: False
    out = readiness.check(st, "target", "migrate")
    assert "delegation" in names(out, False)


def test_a_source_key_that_can_write_is_not_ready(tenant):
    st, state = tenant
    state["mints"] = lambda key, who, scope: True          # even gmail.insert mints
    out = readiness.check(st, "source", "migrate")
    ro = next(r for r in out["checks"] if r["name"] == "read-only")
    assert ro["ok"] is False and "gmail.insert" in ro["detail"]


def test_a_lapsed_service_fails_and_a_timeout_is_unknown(tenant):
    st, state = tenant

    def boom(name):
        raise RuntimeError('<HttpError 401 "Active session is invalid">')
    state["call"] = boom
    out = readiness.check(st, "target", "migrate")
    assert "service: Drive" in names(out, False)

    def slow(name):
        raise TimeoutError("read timed out")
    state["call"] = slow
    out = readiness.check(st, "target", "migrate")
    assert "service: Drive" in names(out, None) and out["ready"] is False

    def busy(name):      # Google's "slow down" comes as a 403 too: one of them opened a notice for an hour and refused a run
        raise http_error(403, "userRateLimitExceeded", "User Rate Limit Exceeded")
    state["call"] = busy
    out = readiness.check(st, "target", "migrate")
    assert "service: Drive" in names(out, None) and not names(out, False)


def test_the_gate_refuses_a_definite_failure_and_runs_past_an_unknown(tenant, monkeypatch, capsys):
    st, state = tenant
    monkeypatch.setenv("BITPORT_READINESS_GATE", "1")
    state["mints"] = lambda key, who, scope: scope != G + "gmail.insert"   # source is read-only

    def slow(name):
        raise TimeoutError("read timed out")
    state["call"] = slow
    readiness.gate(st)                                     # unknown: runs on
    assert "running anyway" in capsys.readouterr().out

    def boom(name):
        raise RuntimeError('<HttpError 401 "Active session is invalid">')
    state["call"] = boom
    with pytest.raises(SystemExit) as e:
        readiness.gate(st)
    assert e.value.code == 2 and "NOT READY" in capsys.readouterr().out


def test_a_project_on_file_for_another_domain_is_not_ready(tmp_path, monkeypatch):
    import control_plane_db as cpdb
    db = str(tmp_path / "cp.db")
    cpdb.apply_migrations(db)
    monkeypatch.setattr(cpdb, "_db_path", lambda: db)
    old, mine = tmp_path / "old.json", tmp_path / "mine.json"
    old.write_text(json.dumps({"project_id": "wsmig-src-50758"}))
    mine.write_text(json.dumps({"project_id": "wsmig-src-1"}))
    with cpdb.rw() as c:
        c.execute("INSERT INTO accounts (email, password_hash, name) VALUES ('a@x','h','A')")
        c.execute("INSERT INTO tenant_configs (account_id, side, domain, sa_key_path) VALUES (1,'source','source.old.com',?)",
                  (str(old),))
    assert readiness._own_project("wsmig-src-50758", "gorkhatweed.com")["ok"] is False
    assert readiness._own_project("wsmig-src-50758", "source.old.com")["ok"] is True
    assert readiness._own_project("wsmig-src-1", "gorkhatweed.com")["ok"] is True
    # One migration's two sides may share it (dharan.gov.np -> new.mdharan.com, 23 Nov 2026); another account may not.
    assert readiness._own_project("wsmig-src-50758", "gorkhatweed.com", account_id=1)["ok"] is True
    assert readiness._own_project("wsmig-src-50758", "gorkhatweed.com", account_id=2)["ok"] is False


# -- the old Workspace gives out one service less (lesson 325) ------------------------------------------------------------
class Asked:
    """Any call of one service, as one person."""

    def __init__(self, says):
        self.execute = says

    def __getattr__(self, _):
        return lambda *a, **k: self


@pytest.fixture
def company(tenant, monkeypatch):
    """a.com with its administrator info@, ann@ and ben@. `says[(service, who)]`: what Google refuses them with."""
    import googleapiclient.discovery as disc
    st, state = tenant
    says, state["mints"] = {}, lambda key, who, scope: scope.endswith(".readonly")
    scopes = [G + f"{x}.readonly" for x in ("admin.directory.user", "drive", "gmail", "calendar", "contacts", "tasks")]
    monkeypatch.setattr(verify_scopes, "migrate_source_scopes", lambda s: scopes)
    monkeypatch.setattr(verify_scopes, "required_scopes", lambda s, side: scopes)
    monkeypatch.setattr(readiness, "_creds", lambda key, scopes, who: who)
    monkeypatch.setattr(readiness, "_seed_key", lambda s: s.source_sa_key)

    def build(api, version, credentials=None, cache_discovery=False):
        domain = credentials.rpartition("@")[2]

        def answer():
            if (api, credentials) in says:
                raise says[(api, credentials)]
            return {"users": [{"primaryEmail": f"{n}@{domain}"} for n in ("ann", "ben", "info")]}
        return Asked(answer)
    monkeypatch.setattr(disc, "build", build)
    monkeypatch.setenv("BITPORT_READINESS_GATE", "1")
    return st, says


def _lack(says, *services, who=("info", "ann", "ben"), domain="a.com"):
    says.update({(s, f"{n}@{domain}"): http_error(*NO_SUCH[s]) for s in services for n in who})


def _service(out, name):
    return next(r for r in out["checks"] if r["name"] == f"service: {name}")


def test_what_is_gone_from_the_old_workspace_holds_nothing_else_up(company, capsys):
    """infinexcreation.com, 2 Jan 2027: its subscription had ended. Calendar and to-dos went first, email an hour and a half later,
    files never; and every catch-up of these hours was refused, because the old administrator had no calendar."""
    st, says = company
    _lack(says, "calendar", "tasks")
    got = readiness.check(st, "source", "migrate", gate=True)
    assert not names(got, False) and names(got, None) == ["service: Calendar", "service: Tasks"]
    row = _service(got, "Calendar")
    assert row["none"] and "no Calendar for any of the 3 people who were asked" in row["detail"]
    readiness.gate(st)
    assert "READINESS: source service: Calendar is not there. Google gives out no Calendar" in capsys.readouterr().out
    says[("calendar", "ben@a.com")] = RuntimeError("invalid_grant: account suspended")      # nobody can use it: it says nothing
    assert _service(readiness.check(st, "source", "migrate", gate=True), "Calendar").get("none")
    says[("calendar", "ben@a.com")] = http_error(503, "backendError")      # no answer is no answer
    assert not _service(readiness.check(st, "source", "migrate", gate=True), "Calendar").get("none")


def test_an_old_administrator_who_alone_lacks_it_is_no_reason_to_refuse(company):
    st, says = company
    _lack(says, "calendar", "gmail", "drive", who=["info"])
    assert readiness.check(st, "source", "migrate", gate=True)["ready"] is True


def test_the_new_workspace_and_a_seed_need_it_all_the_same(company, capsys):
    st, says = company
    _lack(says, "calendar", who=["info"], domain="b.com")
    with pytest.raises(SystemExit):
        readiness.gate(st)
    assert "NOT READY: the new Workspace, b.com: Calendar: its administrator has none" in capsys.readouterr().out
    _lack(says, "drive", who=["info"])
    assert "service: Drive" in names(readiness.check(st, "source", "seed", gate=True), False)


def test_a_start_is_refused_only_where_nothing_is_left_to_migrate(company):
    import start_checks
    st, says = company
    _lack(says, "calendar", "tasks", "drive")
    assert [r["ok"] for r in start_checks.check_ready(st)] == [None, True]      # everybody's email is still there
    _lack(says, "gmail")
    old, new = start_checks.check_ready(st)
    assert old["ok"] is False and "the subscription there has ended or was suspended" in old["detail"] and new["ok"]
