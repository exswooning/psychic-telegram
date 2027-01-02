"""held_slot.py -- hold an account's job slot for box work done by hand, under THIS process's pid (lessons.md row 87).

A hand copy script once held account 11's slot without its own pid, so the reaper read the slot as dead and freed it
mid-run, and another job could have started over it. With this, the slot carries the script's pid (the reaper sees it
alive), and is released however the script ends:

    from scripts.ops.held_slot import held          # or: sys.path + `import held_slot`
    with held(11, "copy-missing-mail"):
        ...                                          # refused (SystemExit 2) when the account has a job running
"""
from __future__ import annotations

import os
import sys
from contextlib import contextmanager

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


@contextmanager
def held(account_id: int, job_name: str):
    import job_admission
    ok, why = job_admission.try_admit(account_id, job_name, pid=os.getpid())
    if not ok:
        print(f"REFUSED: {why}", flush=True)
        raise SystemExit(2)
    try:
        yield
    finally:
        job_admission.release(account_id, job_name)
