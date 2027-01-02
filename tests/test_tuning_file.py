"""Lesson 4: a tuning value (worker counts and the like) took effect only after an API restart. The tuning file is read
at every launch and laid over the job's environment."""
import job_admission


def test_the_tuning_file_is_read_at_each_launch_and_wins(monkeypatch, tmp_path):
    f = tmp_path / "tuning.env"
    monkeypatch.setattr(job_admission, "TUNING_FILE", str(f))
    assert job_admission.with_tuning({"VERIFY_WORKERS": "auto"}) == {"VERIFY_WORKERS": "auto"}     # no file: unchanged
    assert job_admission.with_tuning(None) is None
    f.write_text("# set while a run is live\nDMS_RECONCILE_WORKERS=16\nVERIFY_WORKERS = 8\n")
    got = job_admission.with_tuning({"VERIFY_WORKERS": "auto", "A": "1"})
    assert got == {"VERIFY_WORKERS": "8", "A": "1", "DMS_RECONCILE_WORKERS": "16"}
    f.write_text("VERIFY_WORKERS=4\n")                                                         # changed: the next launch sees it
    assert job_admission.with_tuning({})["VERIFY_WORKERS"] == "4"
    assert job_admission.with_tuning(None)["VERIFY_WORKERS"] == "4"                              # over this process's own env
