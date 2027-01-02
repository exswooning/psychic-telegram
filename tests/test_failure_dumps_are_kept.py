"""Lessons 6 and 7: a sign-in helper's failure screenshots went to /tmp, and a reboot erased them before anyone read
them. They go to logs/dwd/ (DWD_DUMP_DIR), stamped per run."""
import os
import subprocess

import dwd_helper

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_a_dump_goes_to_a_durable_stamped_place(monkeypatch, tmp_path):
    monkeypatch.setenv("DWD_DUMP_DIR", str(tmp_path / "dwd"))
    p = dwd_helper.dump_path("overwrite-before.png")
    assert os.path.dirname(p) == str(tmp_path / "dwd") and os.path.isdir(os.path.dirname(p))
    assert os.path.basename(p).endswith("-overwrite-before.png") and os.path.basename(p)[0].isdigit()
    monkeypatch.delenv("DWD_DUMP_DIR")
    assert dwd_helper.dump_path("x.png").startswith(os.path.join(ROOT, "logs", "dwd"))


def test_no_browser_helper_writes_its_evidence_to_tmp():
    # Lesson 122: dms_approve wrote to the old box's /root/migration, and dms_migrate's message named a /tmp file
    # that no longer existed. Every browser helper, and any literal absolute screenshot path or /tmp pointer.
    files = ["dwd_helper.py", "dms_findpath.py", "dms_migrate.py", "form_relink.py", "gcloud_browser_auth.py",
             "dms_approve.py", "dms_probe.py", "project_creation.py", "setup_notices.py"]
    hits = subprocess.run(["grep", "-n", "screenshot(path=\"/\\|screenshot(path=f\"/\\|open(f\\?\"/tmp/\\|see /tmp/"]
                          + [os.path.join(ROOT, f) for f in files], capture_output=True, text=True).stdout
    assert hits == "", hits


def test_a_failed_admin_console_setting_leaves_the_page(monkeypatch, tmp_path):
    """Lesson 122: project_creation left no screenshot when its checkbox was not found or a save did not land."""
    import project_creation as P
    monkeypatch.setenv("DWD_DUMP_DIR", str(tmp_path / "dwd"))
    shots = []

    class Page:
        url = "https://admin.google.com/ac/managedsettings/923893674115/cloudresourcemanager"
        def goto(self, *a, **k): raise RuntimeError("Timeout 60000ms exceeded")
        def screenshot(self, path, full_page=False): shots.append(path)

    class Browser:
        def close(self): pass

    class PW:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    import playwright.sync_api
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: PW())
    monkeypatch.setattr(P.dwd_helper, "_open_dwd_console", lambda *a, **k: (Browser(), Page()))
    try:
        P.run(None)
    except RuntimeError as exc:
        assert "Timeout" in str(exc)
    else:
        raise AssertionError("the failure must go on")
    assert shots and shots[0].startswith(str(tmp_path / "dwd")) and shots[0].endswith("project-creation-failed.png")



def test_an_import_start_that_fails_keeps_the_page(monkeypatch, tmp_path):
    """Lesson 123: a timeout on a renamed import-console control was reported with no page to look at."""
    import dms_migrate as D
    monkeypatch.setenv("DWD_DUMP_DIR", str(tmp_path / "dwd"))
    shots = []

    class Page:
        url = "about:blank"
        def goto(self, *a, **k): raise RuntimeError("Timeout 30000ms exceeded")
        def screenshot(self, path, full_page=False): shots.append(path)

    class Closable:
        def close(self): pass
        def stop(self): pass
    monkeypatch.setattr(D, "open_console", lambda headful, timeout: (Closable(), Closable(), Page()))
    got = D.start("a.example", "admin@a.example", 30, headful=False, dry_run=True)
    assert not got["ok"] and "Timeout" in got["detail"]
    assert shots and shots[0].endswith("dms-start-failed.png") and shots[0] in got["detail"]
