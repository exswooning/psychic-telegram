"""scripts/ops/limit_probe.py: the safety rules around a write to the source, and what each outcome says about where the limit is."""
import importlib.util
import os
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location("limit_probe", os.path.join(os.path.dirname(__file__), "..", "scripts", "ops", "limit_probe.py"))
lp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lp)

SANDBOX = SimpleNamespace(source_domain="a.sandbox.test")


def test_it_refuses_while_any_job_of_the_account_runs(monkeypatch):
    import domain_guard
    monkeypatch.setattr(domain_guard, "refuse_reason", lambda d, a="": "")
    assert "1 job(s)" in lp.refusal(SANDBOX, [{"job_name": "migrate"}], no_source=False)
    assert "1 job(s)" in lp.refusal(SANDBOX, [{"job_name": "migrate"}], no_source=True)      # even a target-only probe waits


def test_it_refuses_a_source_that_is_not_a_declared_sandbox_but_a_target_only_probe_does_not_care(monkeypatch):
    import domain_guard
    monkeypatch.setattr(domain_guard, "refuse_reason", lambda d, a="": f"{d} is protected")
    assert lp.refusal(SANDBOX, [], no_source=False) == "a.sandbox.test is protected"
    assert lp.refusal(SANDBOX, [], no_source=True) == ""


@pytest.mark.parametrize("target,source,words", [
    ({"upload": "OK", "copy": "OK"}, {"upload": "OK", "copy": "REFUSED"}, "COPIES made on the SOURCE"),
    ({"upload": "OK", "copy": "OK"}, {"upload": "OK", "copy": "OK"}, "Nothing is refusing"),
    ({"upload": "OK", "copy": "REFUSED"}, {"upload": "OK", "copy": "REFUSED"}, "TARGET side is refusing"),
    ({"upload": "OK", "copy": "OK"}, None, "source was not probed"),
])
def test_the_verdict_says_where_the_limit_is(target, source, words):
    assert words in lp.verdict(target, source)


def test_a_refused_copy_is_an_answer_not_a_crash():
    def refuse():
        raise RuntimeError("HTTP 403 userRateLimitExceeded: User rate limit exceeded.")
    assert lp._try(refuse)[0] == "REFUSED"
    assert lp._try(lambda: "id1") == ("OK", "id1")
    assert lp._try(lambda: (_ for _ in ()).throw(RuntimeError("HTTP 500")))[0] == "ERROR"


def test_cleanup_deletes_every_file_it_made_by_name():
    deleted = []

    class Drive:
        def files(self): return self
        def list(self, q, fields, spaces): self.q = q; return self
        def execute(self): return {"files": [{"id": "a"}, {"id": "b"}]}
        def delete(self, fileId): deleted.append(fileId); return SimpleNamespace(execute=lambda: None)
    d = Drive()
    assert lp.cleanup(d, "bitport-limit-probe-X", "source") == 2 and deleted == ["a", "b"]
    assert "bitport-limit-probe-X-source" in d.q


@pytest.mark.parametrize("source,pull,words", [
    ({"copy": "REFUSED", "upload": "OK"}, "OK", "PULL WORKS"),
    ({"copy": "REFUSED", "upload": "OK"}, "REFUSED", "whoever makes it"),
    ({"copy": "OK", "upload": "OK"}, "OK", "at a cap stop"),
    ({"copy": "OK"}, None, ""),
])
def test_the_pull_verdict_needs_the_source_to_be_refusing(source, pull, words):
    out = lp.pull_verdict(source, pull)
    assert (words in out) if words else out == ""
