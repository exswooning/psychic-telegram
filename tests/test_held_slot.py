"""Lesson 87: box work by hand holds the slot under its own pid and always gives it back."""
import importlib.util
import os

import pytest

import job_admission

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("held_slot", os.path.join(ROOT, "scripts", "ops", "held_slot.py"))
hs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hs)


def _row(aid, name):
    return [r for r in job_admission.list_active() if r.get("account_id") == aid and r.get("job_name") == name]


def test_the_slot_carries_this_pid_and_is_released_even_on_an_error():
    with pytest.raises(RuntimeError):
        with hs.held(97, "hand-copy"):
            assert _row(97, "hand-copy")[0]["pid"] == os.getpid()
            raise RuntimeError("the script failed")
    assert _row(97, "hand-copy") == []


def test_a_busy_account_refuses():
    ok, _ = job_admission.try_admit(98, "hand-copy", pid=os.getpid())
    assert ok
    try:
        with pytest.raises(SystemExit):
            with hs.held(98, "hand-copy"):
                pass
    finally:
        job_admission.release(98, "hand-copy")
