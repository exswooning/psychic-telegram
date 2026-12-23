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
    files = ["dwd_helper.py", "dms_findpath.py", "dms_migrate.py", "form_relink.py", "gcloud_browser_auth.py"]
    hits = subprocess.run(["grep", "-n", "screenshot(path=\"/tmp\\|screenshot(path=f\"/tmp\\|open(f\\?\"/tmp/"]
                          + [os.path.join(ROOT, f) for f in files], capture_output=True, text=True).stdout
    assert hits == "", hits
