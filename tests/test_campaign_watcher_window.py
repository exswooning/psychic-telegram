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
    assert C.run_scenario(sc, D(), "n", set())["status"] == "UNVERIFIED"          # F-disk has not run
    C.append_result("n", {"id": sc.inject["opens_in"], "status": "PASS", "user": "t05",
                          "started_at": "2026-12-16T00:00:00Z"})
    d = D()
    C.run_scenario(sc, d, "n", set())
    assert d.started == "2026-12-16T00:00:00Z"
