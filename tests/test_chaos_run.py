"""chaos_run: refused on a government or protected pair; reads the run's own PASS markers."""
import importlib.util
import os
from types import SimpleNamespace

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("chaos_run", os.path.join(HERE, "scripts", "ops", "chaos_run.py"))
C = importlib.util.module_from_spec(spec)
spec.loader.exec_module(C)


def test_a_government_pair_is_refused():
    assert "government" in C.refuse_reason(SimpleNamespace(source_domain="dharan.gov.np", target_domain="new.mdharan.com"))


def test_pass_markers_and_the_runs_pid_are_read_from_its_log(tmp_path, monkeypatch):
    log = tmp_path / "migrate.x.log"
    log.write_text("READINESS: ok\nPASS 1/3 pid=4242: drive\n")
    assert C.run_pid(str(log)) == 4242
    monkeypatch.setattr(C, "alive", lambda pid: True)
    assert C.wait_pass(str(log), 1, 5) is True
    monkeypatch.setattr(C, "alive", lambda pid: False)
    assert C.wait_pass(str(log), 2, 5) is False      # the run is gone: never waits out the timeout


def test_a_run_that_has_not_printed_its_first_pass_is_not_dead(tmp_path, monkeypatch):
    log = tmp_path / "migrate.y.log"
    log.write_text("READINESS: ok\n")
    monkeypatch.setattr(C, "alive", lambda pid: False)
    monkeypatch.setattr(C.time, "sleep", lambda s: log.write_text("PASS 1/3 pid=7: drive\n"))      # the marker appears while it waits
    assert C.wait_pass(str(log), 1, 60) is True
