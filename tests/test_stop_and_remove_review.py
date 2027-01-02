"""The dashboard's Stop and Remove setup, and the cutover list, read on 27 Dec 2026 (lessons 180-184)."""
import json
import subprocess
import types

import pytest


@pytest.fixture
def ps(monkeypatch):
    import webui

    def lines(*rows):
        real = subprocess.run
        monkeypatch.setattr(subprocess, "run", lambda a, *x, **k: types.SimpleNamespace(
            stdout="\n".join(rows), returncode=0) if a[:1] == ["ps"] else real(a, *x, **k))
    monkeypatch.setattr(webui.job_admission, "list_active", lambda: [
        {"pid": 50, "account_id": 13, "job_name": "repair"}])
    return lines


def test_a_stop_reaches_only_a_job_of_a_migration_the_caller_may_open(ps):
    import webui
    ps("41 9 python main.py --account-id 13 migrate --services drive", "42 9 python main.py --account-id 7 delta",
       "43 9 python tally.py", "1 9 /sbin/init")
    mine = lambda owner: owner == 7      # noqa: E731
    assert webui.stoppable_by(42, mine) == ""
    assert "another account" in webui.stoppable_by(41, mine)
    assert "another account" in webui.stoppable_by(43, mine)          # nobody's: a superadmin's to stop
    assert "another account" in webui.stoppable_by(50, mine)          # known only by its admission row
    assert "not a migration job" in webui.stoppable_by(1, lambda owner: True)


def test_the_polite_stop_refuses_a_pid_that_is_no_job(monkeypatch):
    """As root, the first press sent SIGINT to whatever number it was given."""
    pytest.importorskip("httpx")
    import asyncio
    import api_server
    import api_routes_adminless as r
    import webui
    sent = []
    monkeypatch.setattr(r.os, "kill", lambda pid, sig: sig and sent.append((pid, sig)))
    monkeypatch.setattr(webui, "_external_processes", lambda: [])
    monkeypatch.setattr(r.job_admission, "list_active", lambda: [])
    monkeypatch.setattr(r.job_admission, "stop_asked", lambda pid: False)

    async def gated(op, action, body, target, fn, **k):
        return fn()
    monkeypatch.setattr(api_server, "_gated", gated)
    op = types.SimpleNamespace(is_superadmin=True, account_id=1, login_id=1)
    ok, why = asyncio.run(r.job_stop(1, types.SimpleNamespace(force=False, reason="x"), op))
    assert not ok and "not a migration job" in why and sent == []


@pytest.fixture
def setup(monkeypatch, tmp_path):
    import accounts_auth
    import lifecycle
    import remove_tenant_setup as rts
    calls, forgot = [], []
    monkeypatch.setattr(rts.teardown_tenant, "run_teardown",
                        lambda project, client, admin, pw: calls.append((project, client, admin)) or {"ok": True, "phases": []})
    monkeypatch.setattr(accounts_auth, "forget_tenant_config", lambda a, s: forgot.append((a, s)))
    monkeypatch.setattr(rts.oauth_store, "forget_users", lambda d: [])
    monkeypatch.setattr(rts, "Settings", lambda **k: types.SimpleNamespace(
        source_admin="admin@old.test", target_admin="admin@new.test", db_path="x"))

    def conf(*rows):
        cfgs = []
        for account, side, project, client in rows:
            p = tmp_path / f"{account}-{side}.json"
            p.write_text(json.dumps({"project_id": project, "client_id": client}))
            cfgs.append({"account_id": account, "side": side, "domain": "d", "sa_key_path": str(p)})
        monkeypatch.setattr(lifecycle, "_configs", lambda account_id=None: cfgs)
        monkeypatch.setattr(lifecycle.glob, "glob", lambda p: [])
        monkeypatch.setattr(accounts_auth, "get_tenant_config", lambda a, s: next(
            (c for c in cfgs if (c["account_id"], c["side"]) == (a, s)), None))
    return types.SimpleNamespace(conf=conf, calls=calls, forgot=forgot, dir=tmp_path,
                                 run=lambda a, side: rts.remove(side, "d", "", "pw", a, wipe_data=False))


def test_remove_setup_removes_the_project_and_grant_on_file(setup):
    setup.conf((7, "source", "p-src", "111"), (7, "target", "p-tgt", "222"))
    assert setup.run(7, "source")["ok"]
    assert setup.calls == [("p-src", "111", "admin@old.test")] and setup.forgot == [(7, "source")]
    assert not (setup.dir / "7-source.json").exists()


def test_a_project_both_sides_share_is_kept_and_only_this_sides_grant_goes(setup):
    setup.conf((7, "source", "p-one", "111"), (7, "target", "p-one", "111"))
    setup.run(7, "target")
    assert setup.calls == [("", "111", "admin@new.test")]


def test_a_project_another_account_uses_is_left_alone(setup):
    setup.conf((2, "source", "p-one", "111"), (3, "source", "p-one", "111"))
    res = setup.run(2, "source")
    assert setup.calls == [] and any("left in place" in p["detail"] for p in res["phases"])


def test_google_and_bitport_are_not_apps_to_sign_back_into(monkeypatch, tmp_path):
    import source_guard
    import third_party_scan as tps
    key = tmp_path / "k.json"
    key.write_text(json.dumps({"client_id": "118"}))
    act = {"actor": {"email": "info@old.test"}, "id": {"time": "2026-12-26"}}
    monkeypatch.setattr(source_guard, "_events", lambda svc, app, since: [
        (act, {"name": "authorize"}, {"app_name": n, "client_id": c}) for n, c in (
            ("118", "118"), ("Google Chrome", "77185425430.apps.googleusercontent.com"),
            ("Data Migration (New)", "112848987052144057937"), ("OpenAI", "799"))] if app == "token" else [])
    from google.oauth2 import service_account
    import googleapiclient.discovery as gd
    monkeypatch.setattr(service_account.Credentials, "from_service_account_file", classmethod(lambda *a, **k: None))
    monkeypatch.setattr(gd, "build", lambda *a, **k: None)
    st = types.SimpleNamespace(source_sa_key=str(key), target_sa_key="", source_admin="a", target_admin="b")
    assert list(tps.google_apps(tps._reports_events(st, "source", 180))) == ["OpenAI"]


@pytest.mark.parametrize("out, want", [
    (';; communications error to 1.1.1.1#53: timed out\n"v=spf1 ~all"\n', ["v=spf1 ~all"]),
    (";; connection timed out; no servers could be reached\n", None), ("", [])])
def test_one_lost_dns_packet_is_not_a_failed_lookup(monkeypatch, out, want):
    import mail_dns
    monkeypatch.setattr(mail_dns.subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout=out, returncode=0))
    assert mail_dns.dig("d", "TXT") == want


def test_the_boxs_own_key_and_log_are_a_superadmins(monkeypatch):
    """Any signed-in client could replace the box's AI key, and read the newest log on the box, whoever's it was."""
    pytest.importorskip("httpx")
    import asyncio
    import api_server
    import api_routes_checks as c
    import control_plane_db as cpdb
    monkeypatch.setattr(cpdb, "begin_action", lambda *a, **k: 1)
    monkeypatch.setattr(cpdb, "finish_action", lambda *a, **k: None)
    wrote = []
    monkeypatch.setattr(c.ai_diagnostics, "write_key", lambda *a: wrote.append(a))
    monkeypatch.setattr(c.ai_diagnostics, "gather_context", lambda *a: "another client's log")
    op = api_server.Operator(name="client", role="admin", account_id=7, login_id=7, is_superadmin=False)
    for call in (lambda: c.ai_save_key(api_server.SaveAiKey(key="k" * 20, reason="mine now"), op),
                 lambda: c.ai_context(api_server.AnalyzeRequest(), op), lambda: c.ai_analyze(api_server.AnalyzeRequest(), op)):
        with pytest.raises(api_server.HTTPException) as e:
            asyncio.run(call())
        assert e.value.status_code == 403
    assert wrote == []


def test_the_emergency_revert_is_a_superadmins(monkeypatch):
    pytest.importorskip("httpx")
    import asyncio
    import api_server
    import api_routes_adminless as r
    import control_plane_db as cpdb
    monkeypatch.setattr(cpdb, "begin_action", lambda *a, **k: 1)
    monkeypatch.setattr(cpdb, "finish_action", lambda *a, **k: None)
    op = api_server.Operator(name="client", role="admin", account_id=7, login_id=7, is_superadmin=False)
    body = api_server.RevertPublic(reason="incident", tenant="target", confirm="REVERT")
    with pytest.raises(api_server.HTTPException) as e:
        asyncio.run(r.revert_public(body, op))
    assert e.value.status_code == 403
