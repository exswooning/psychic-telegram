"""A live watcher is read from when the scenario that opens it started, not from the check's own start
(fp2-live, 16 Dec 2026: every live watcher read "could not read")."""
import campaign as C
import campaign_scenarios as S


class D(C.Driver):
    poll = 0
    started = None

    def sleep(self, seconds): pass

    def facts(self, user, since=None):
        return {"incidents": {"disk_full": {"opens", "closes"}}} if self.started == "2026-12-16T00:00:00Z" else {}

    def incidents(self):
        return {"disk_full": {"opens", "closes"}} if self.started == "2026-12-16T00:00:00Z" else {}


def test_reads_from_the_causing_scenario(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "HERE", str(tmp_path))
    sc = S.by_id()["watch:disk_full:opens"]
    row = C.run_scenario(sc, D(), "n", set())                    # F-disk has not run: its offline test stands
    assert row["status"] == "COVERED" and "has not run" in row["reason"] and sc.unit_test in row["reason"]
    C.append_result("n", {"id": sc.inject["opens_in"], "status": "UNVERIFIED", "user": None,
                          "started_at": "2026-12-16T07:57:22Z", "reason": "not automated yet: every twin is used"})
    d = D()
    assert C.run_scenario(sc, d, "n", set())["status"] == "COVERED" and d.started is None   # tried, caused nothing
    C.append_result("n", {"id": sc.inject["opens_in"], "status": "PASS", "user": "t05",
                          "started_at": "2026-12-16T00:00:00Z"})
    d = D()
    C.run_scenario(sc, d, "n", set())
    assert d.started == "2026-12-16T00:00:00Z"


def test_every_benchmark_and_watcher_names_a_test_that_exists():
    """fableplan2 rows 4 and 5 with no sandbox (a. and b. stopped serving Drive and mail on 16 Dec 2026): a scenario
    whose cause never ran is read COVERED by its named test, so every one must name a test that exists."""
    import os
    import pathlib
    for sc in S.all_scenarios():
        if sc.group not in ("benchmarks", "watchers") or sc.id.endswith(":pass") or not (
                sc.inject.get("failure") or sc.inject.get("opens_in") or sc.how == "unseedable"):
            continue
        path, _, fn = sc.unit_test.partition("::")
        assert path and os.path.isfile(os.path.join(C.HERE, path)), sc.id
        assert not fn or f"def {fn}(" in pathlib.Path(C.HERE, path).read_text(encoding="utf-8"), sc.id
