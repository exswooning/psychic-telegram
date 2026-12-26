import resources


def test_one_settings_worth_of_recommend_calls_reads_the_system_once(monkeypatch):
    calls = []
    real = resources.probe
    monkeypatch.setattr(resources, "probe", lambda: calls.append(1) or real())
    monkeypatch.setattr(resources, "_probe_cache", None)
    for _ in range(4):           # Settings() sizes four fields through recommend()
        resources.recommend()
    assert len(calls) == 1
