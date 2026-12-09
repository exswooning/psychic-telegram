"""a. -> b., 9 Dec 2026: a mail worker process aborted (glibc "double free", rc=-6) because one Gmail client was shared
by its threads, and the pass then retried nothing: its users stayed RUNNING and the run exited 0."""
import json
import subprocess
import threading

import pytest

import main
import wipe_dms_mail


def test_the_purge_client_is_one_per_thread(gmail_migrator, monkeypatch):
    monkeypatch.setattr(wipe_dms_mail, "_client", lambda settings, user: object())
    got = {}

    def grab(k):
        got[k] = (gmail_migrator._purge_client(), gmail_migrator._purge_client())

    threads = [threading.Thread(target=grab, args=(k,)) for k in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert got[0][0] is got[0][1] and got[1][0] is got[1][1]       # cached within a thread
    assert got[0][0] is not got[1][0]                               # never shared between threads


class _Proc:
    def __init__(self, rc):
        self.returncode = rc

    def poll(self):
        return self.returncode

    def send_signal(self, sig):
        pass


def _fake_popen(plan):
    """plan: a list of return codes, one per spawn in order; 0 writes a result file, anything else writes none."""
    calls = []

    def popen(argv, env=None):
        rc = plan[len(calls)]
        calls.append(env["MIGRATE_SHARD"])
        if rc == 0:
            out = argv[argv.index("--results") + 1]
            json.dump([{"source": env["MIGRATE_SHARD"]}], open(out, "w"))
        return _Proc(rc)
    return popen, calls


def test_a_process_that_dies_is_run_again_and_its_users_come_back(monkeypatch, settings):
    popen, calls = _fake_popen([0, -6, 0])
    monkeypatch.setattr(subprocess, "Popen", popen)
    out = main._run_pass_in_processes(settings, {"gmail"}, False, 0, None, 2)
    assert calls == ["0/2", "1/2", "1/2"]
    assert sorted(r["source"] for r in out) == ["0/2", "1/2"]


def test_a_process_that_dies_twice_stops_the_run(monkeypatch, settings):
    popen, _ = _fake_popen([0, -6, -6])
    monkeypatch.setattr(subprocess, "Popen", popen)
    with pytest.raises(RuntimeError, match="died twice"):
        main._run_pass_in_processes(settings, {"gmail"}, False, 0, None, 2)
