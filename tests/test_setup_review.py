"""The 27 Dec 2026 code review of setup, the import's start and old links in moved mail (lessons 169-173)."""
import json
import os
import types

import dms_link_rewrite
import dms_migrate
import full_setup
import gcloud_browser_auth as ga
import job_admission
import known_issues
import provision_gcp as pg
import remove_tenant_setup as rts
import verify_sample as V
from tests.conftest import SRC_USER, TGT_USER
from tests.test_dms_link_rewrite import LINKED, SRC_FILE, TGT_FILE


def _moved_as_it_was(auth, db, settings):
    settings.rewrite_drive_links = True
    auth.source_gmail(SRC_USER).add_message(LINKED, ["INBOX"])
    auth.target_gmail(TGT_USER).add_message(LINKED, ["INBOX"])
    sid, tid = next(iter(auth.source_gmail(SRC_USER).messages)), next(iter(auth.target_gmail(TGT_USER).messages))
    db.record_mapping(SRC_USER, sid, tid, "message")


def _mail(auth, db, settings):
    return V.run(auth, db, settings, [SRC_USER], ("gmail",), progress=lambda *_: None)


def test_an_imported_email_that_opens_the_old_file_is_named(auth, db, settings, identity):
    _moved_as_it_was(auth, db, settings)
    assert _mail(auth, db, settings)["verdict"] == "IDENTICAL"             # its file has no copy: nothing to repoint
    db.record_mapping(SRC_USER, SRC_FILE, TGT_FILE, "file")
    r = _mail(auth, db, settings)
    (item,) = r["users"][SRC_USER]["gmail"]["differences"]
    assert r["verdict"] == "DIFFERENCES" and item["diffs"] == ["Drive links still open the old file: 1"]
    assert known_issues.classify("gmail", item) == "gmail.old_drive_links"


def test_the_rewriter_takes_a_recorded_but_unrewritten_copy(gmail_migrator, auth, db, settings, identity):
    _moved_as_it_was(auth, db, settings)
    db.record_mapping(SRC_USER, SRC_FILE, TGT_FILE, "file")
    tgt = auth.target_gmail(TGT_USER)
    r = dms_link_rewrite.rewrite_user(gmail_migrator, tgt, apply=True, say=lambda *_: None)
    assert r["counts"] == {"rewritten": 1}
    assert _mail(auth, db, settings)["verdict"] == "IDENTICAL"


class _ImportPage:
    """An import console with every step done; only what Step 3 and Start touch is answered."""
    url = "https://admin.google.com/ac/migrate/googleworkspace"

    def goto(self, *a, **k): pass
    def wait_for_timeout(self, ms): pass
    def screenshot(self, **k): pass
    def inner_text(self, sel): return ""
    def get_by_role(self, *a, **k): return types.SimpleNamespace(count=lambda: 0)
    def locator(self, *a, **k): return types.SimpleNamespace(count=lambda: 0)


def _start(monkeypatch, tmp_path, dated):
    monkeypatch.setenv("DWD_DUMP_DIR", str(tmp_path))
    pressed = []
    go = types.SimpleNamespace(is_enabled=lambda: True, click=lambda: pressed.append(1), is_visible=lambda: True)
    closable = types.SimpleNamespace(close=lambda: None, stop=lambda: None)
    monkeypatch.setattr(dms_migrate, "open_console", lambda *a: (closable, closable, _ImportPage()))
    monkeypatch.setattr(dms_migrate, "_find_first",
                        lambda page, sels, *a, **k: go if any(
                            dms_migrate.STEP4_BUTTON in s or s == 'text="Connected"' for s in sels) else None)
    monkeypatch.setattr(dms_migrate, "_set_earliest_date", lambda page: dated)
    return dms_migrate.start("a.example", "admin@a.example", 30, headful=False, dry_run=False), pressed


def test_an_import_whose_start_date_was_not_set_is_not_started(monkeypatch, tmp_path):
    got, pressed = _start(monkeypatch, tmp_path, dated=True)
    assert pressed == [1] and got["ok"], got
    got, pressed = _start(monkeypatch, tmp_path, dated=False)
    assert pressed == [] and not got["ok"] and "start date" in got["detail"]


def test_another_projects_key_is_replaced_and_put_back_when_that_fails(monkeypatch, tmp_path):
    dest = tmp_path / "source-sa.json"
    dest.write_text(json.dumps({"project_id": "old", "client_id": "old"}))
    monkeypatch.setattr(pg, "run", lambda *a, **k: (1, "PERMISSION_DENIED"))
    assert pg.create_key("new", "sa@new", str(dest), [], False, False) is False
    assert pg.project_of(str(dest)) == "old" and len(os.listdir(tmp_path)) == 1

    def made(argv, **k):
        dest.write_text(json.dumps({"project_id": "new", "client_id": "new"}))
        return 0, ""
    monkeypatch.setattr(pg, "run", made)
    assert pg.create_key("new", "sa@new", str(dest), [], False, False) is True
    import api_server
    assert pg.project_of(str(dest)) == "new"
    assert [api_server._SET_ASIDE.search(n) is not None for n in os.listdir(tmp_path) if n != dest.name] == [True]


def test_setup_creates_the_accounts_of_its_own_account(monkeypatch, tmp_path):
    from tests.test_full_setup import _fake_provision_side
    for k in ("TARGET_DOMAIN", "TARGET_ADMIN"):
        monkeypatch.setenv(k, os.environ.get(k, ""))
    monkeypatch.setattr(full_setup, "_drive_sdk_off", lambda key, admin: False)
    monkeypatch.setattr(full_setup.provision_gcp, "gcloud_ready", lambda: (True, "me"))
    monkeypatch.setattr(full_setup.provision_gcp, "detect_org", lambda env=None: "")
    monkeypatch.setattr(full_setup.provision_gcp, "provision_side", _fake_provision_side())
    monkeypatch.setattr(full_setup.provision_gcp, "client_id_of", lambda p: "42")
    monkeypatch.setattr(full_setup.gcloud_browser_auth, "configure_chat_app", lambda *a, **k: (True, ""))
    monkeypatch.setattr(full_setup.dwd_helper, "run", lambda *a, **k: 0)
    monkeypatch.setattr(full_setup.verify_scopes, "required_scopes", lambda s, t: ["scope-a"])
    monkeypatch.setattr(full_setup.verify_scopes, "verify", lambda s, t, scopes: [{"scope": x, "ok": True} for x in scopes])
    monkeypatch.setattr(full_setup.accounts_auth, "update_tenant_config", lambda *a, **k: None)
    monkeypatch.setattr(full_setup.accounts_auth, "get_tenant_config", lambda *a, **k: {})
    import subprocess
    ran = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **k: ran.append(argv) or types.SimpleNamespace(
        returncode=0, stdout="", stderr=""))
    full_setup.run_full_setup("target", "b.example.com", "admin@b.example.com", "pw", account_id=7,
                              keys_dir=str(tmp_path), provision_users=True)
    (argv,) = [a for a in ran if "provision-users" in a]
    assert argv[argv.index("--account-id") + 1] == "7" and argv.index("--account-id") < argv.index("provision-users")


def test_a_running_setup_keeps_its_slot_and_does_not_block_its_own_child(monkeypatch, tmp_path):
    import control_plane_db as cpdb
    from db import MigrationDB
    monkeypatch.setenv("MIGRATION_DB", str(tmp_path / "cp.db"))
    MigrationDB(str(tmp_path / "cp.db"))
    cpdb.apply_migrations()
    assert job_admission.try_admit(7, "full_setup", os.getppid())[0]            # what started this process
    assert job_admission.adopt_or_admit(7, "provision-users", os.getpid()) == (True, "")
    job_admission.release(7, "provision-users")
    job_admission.release(7, "full_setup")
    assert job_admission.try_admit(7, "full_setup", os.getpid())[0]             # somebody else's setup still blocks it
    assert not job_admission.adopt_or_admit(7, "provision-users", 999999)[0]


def test_both_console_launches_record_their_pid():
    """try_admit has no pid yet, and a slot without one is reaped after two minutes while the setup still runs."""
    import inspect
    import api_server  # noqa: F401 - the routes load through it
    import api_routes_cloud as R
    for fn, name in ((R.full_setup_start, "full_setup"), (R.teardown_start, "teardown")):
        src = inspect.getsource(fn)
        assert src.index("subprocess.Popen") < src.index("record_pid(") < src.index("_wait_then_release")
        assert f'"{name}", proc.pid)' in src


def test_a_sign_in_refused_after_gcloud_signed_in_is_revoked(monkeypatch, tmp_path):
    class Proc:
        stdin = None
        stdout = types.SimpleNamespace(readline=lambda: "https://accounts.google.com/o/oauth2/auth?x=1\n", read=lambda: "")
        def poll(self): return None
        def kill(self): pass
    monkeypatch.setattr(ga.shutil, "which", lambda n: "/usr/bin/gcloud")
    monkeypatch.setattr(ga.tempfile, "mkdtemp", lambda prefix: str(tmp_path / "cloudsdk-x"))
    monkeypatch.setattr(ga.subprocess, "Popen", lambda *a, **k: Proc())
    monkeypatch.setattr(ga, "_drive_browser", lambda *a, **k: "Google Cloud terms review declined.")
    ran = []
    monkeypatch.setattr(ga.subprocess, "run", lambda argv, **k: ran.append(argv))
    assert ga.login("admin@a.example", "pw", timeout=30)[0] is False
    assert ["gcloud", "auth", "revoke", "--all", "--quiet"] in ran


def test_a_setup_not_fully_removed_keeps_what_names_the_rest(monkeypatch, tmp_path):
    key = tmp_path / "source-sa.json"
    key.write_text("{}")
    forgot = []
    monkeypatch.setattr(rts, "Settings", lambda **k: types.SimpleNamespace(db_path="x", source_domain="a.example"))
    monkeypatch.setattr(rts.accounts_auth, "get_tenant_config", lambda *a: {"sa_key_path": str(key)})
    monkeypatch.setattr(rts.accounts_auth, "forget_tenant_config", lambda *a: forgot.append(a))
    answer = {"ok": False, "phases": [{"name": "delete project", "status": "failed", "detail": "refused"}]}
    monkeypatch.setattr(rts.teardown_tenant, "run_teardown", lambda *a: answer)
    go = lambda: rts.remove("source", "a.example", "admin@a.example", "pw", 7, "p", "c", wipe_data=False)  # noqa: E731
    assert go()["ok"] is False and forgot == [] and key.exists()
    answer.update(ok=True, phases=[{"name": "delete project", "status": "ok", "detail": ""}])
    assert go()["ok"] is True and forgot == [(7, "source")] and not key.exists()


def test_stopping_a_setup_signs_gcloud_out(monkeypatch):
    import inspect
    import api_server  # noqa: F401 - the routes load through it
    import api_routes_cloud as R
    src = inspect.getsource(R.full_setup_stop)
    assert src.index("killpg") < src.index("throwaways()") < src.index("cleanup(config)") and "busy()" in src




def test_a_teardown_takes_back_each_persons_sign_in(monkeypatch, tmp_path):
    import oauth_store
    d = str(tmp_path / "user-tokens")
    for who in ("a@x.example", "b@x.example"):
        oauth_store.save_user(d, who, {"refresh_token": "r-" + who})
    asked = []

    def revoke(token):
        asked.append(token)
        if token.startswith("r-a"):
            raise OSError("HTTP Error 400: invalid_token")
    assert oauth_store.forget_users(d, revoke) == ["a@x.example", "b@x.example"]
    assert asked == ["r-a@x.example", "r-b@x.example"] and oauth_store.signed_in(d) == []
    import lifecycle
    seen = []
    monkeypatch.setattr(lifecycle, "HERE", str(tmp_path))
    monkeypatch.setattr(lifecycle, "plan", lambda aid: [])
    monkeypatch.setattr(lifecycle, "_configs", lambda aid=None: [])
    monkeypatch.setattr(lifecycle.admin_secrets, "forget_teardown_logins", lambda aid: None)
    monkeypatch.setattr(lifecycle.gcloud_signout, "busy", lambda: "a test")
    monkeypatch.setattr(oauth_store, "forget_users", lambda path: seen.append(path) or ["a@x.example"])
    assert lifecycle.teardown(12, None)["signInsRemoved"] == ["a@x.example"]
    assert seen == [str(tmp_path / "keys" / "12" / "user-tokens")]


def test_a_write_check_google_did_not_answer_is_not_a_pass(monkeypatch, tmp_path):
    import readiness
    key = tmp_path / "k.json"
    key.write_text(json.dumps({"project_id": "p", "client_id": "c"}))
    st = types.SimpleNamespace(source_domain="a.example", source_admin="admin@a.example", source_sa_key=str(key),
                               source_auth="admin", source_read_only=False, account_id=7)
    monkeypatch.setattr(readiness, "_own_project", lambda *a: readiness._row("own project", True))
    import verify_scopes
    monkeypatch.setattr(verify_scopes, "migrate_source_scopes", lambda s: [])
    row = lambda: next(r for r in readiness.check(st, "source", "migrate", gate=True)["checks"]  # noqa: E731
                       if r["name"] == "read-only")
    monkeypatch.setattr(verify_scopes, "probe_scope", lambda *a, **k: (False, "not delegated"))
    assert row()["ok"] is True
    monkeypatch.setattr(verify_scopes, "probe_scope", lambda *a, **k: (False, "The read operation timed out"))
    assert row()["ok"] is None


def test_the_links_command_gives_the_address_bitport_serves(monkeypatch, capsys):
    import config
    import db as ledger
    import user_signin as U
    monkeypatch.setattr(config, "Settings", lambda **k: types.SimpleNamespace(source_auth="user", db_path="x", **k))
    monkeypatch.setattr(U, "_client", lambda s: {"web": {"redirect_uris": ["https://box.example/api/v2/signin/callback"]}})
    monkeypatch.setattr(ledger, "MigrationDB", lambda p: types.SimpleNamespace(
        all_identities=lambda: [{"source_email": "a@x.example", "entity_type": "user"}]))
    assert U.main(["links", "--account-id", "12"]) == 0
    assert capsys.readouterr().out.strip() == "a@x.example\thttps://box.example/api/v2/signin?account=12&u=a%40x.example"
