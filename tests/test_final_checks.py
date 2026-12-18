"""final_checks: the checks after a migration as one workflow -- steps in order, each saved as it ends, an error stops
it, and a start again resumes at the step it reached (Temporal's pattern on run_phases)."""
import os

import final_checks as F
import run_phases


def _steps(calls, fail=None):
    def make(name):
        def step(ctx):
            calls.append(name)
            if fail and name in fail:
                fail.discard(name)
                raise F.StepFailed(f"{name} broke")
            return f"{name} ok"
        return step
    return {n: make(n) for n in F.STEPS}


def test_every_step_runs_in_order_once(db, settings):
    calls = []
    assert F.run(5, settings.db_path, steps=_steps(calls)) == 0
    assert calls == list(F.STEPS)
    rec = run_phases.latest(db.conn)
    assert rec["state"] == run_phases.DONE and [p["note"] for p in rec["phases"]][:2] == ["delta ok", "dms ok"]


def test_an_error_stops_it_and_a_start_again_resumes_there(db, settings):
    calls = []
    assert F.run(5, settings.db_path, steps=_steps(calls, fail={"verify"})) == 1
    assert calls == ["delta", "dms", "holds", "verify"]
    rec = run_phases.latest(db.conn)
    assert {p["name"]: p["state"] for p in rec["phases"]}["verify"] == run_phases.FAILED
    calls.clear()
    assert F.run(5, settings.db_path, steps=_steps(calls)) == 0
    assert calls == ["verify", "purge", "tally", "gate", "recheck", "gate_again"]      # the done steps are not re-run
    assert run_phases.latest(db.conn)["resumes"] == 1


def test_a_second_start_is_refused_while_it_runs(db, settings):
    run_phases.begin(db, list(F.STEPS), follow_ons=[], pid=os.getpid())     # this process stands in for the workflow
    assert F.running(settings.db_path) == os.getpid()
    for name in F.STEPS:
        run_phases.set_state(db, None, name, run_phases.DONE)
    assert F.running(settings.db_path) is None
