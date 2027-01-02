"""scripts/ops/speed_check.py: the verdict on download-and-upload follows the Drive download speed, not the plan's headline speed."""
import importlib.util
import os

spec = importlib.util.spec_from_file_location("speed_check", os.path.join(os.path.dirname(__file__), "..", "scripts", "ops", "speed_check.py"))
sc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sc)


def test_the_verdict_follows_drive_speed_against_the_5_mb_s_line():
    assert "not measured" in sc.verdict(None)
    assert "Not worth it" in sc.verdict(1.3) and "112 GB a day" in sc.verdict(1.3)       # l3novo, 6 Dec 2026
    assert "can add real throughput" in sc.verdict(13.0)                                  # the Mac with Tailscale off
    assert "Not worth it" in sc.verdict(4.9) and "can add" in sc.verdict(5.0)


def test_parallel_transfers_are_summed_over_the_slowest_ones_time():
    assert sc.parallel(lambda i: (10_000_000, 2.0 + i), n=3) == 30_000_000 / 1e6 / 4.0
    assert sc.mb_per_s(5_000_000, 0) == 0.0


def test_main_prints_each_line_without_a_drive_account(monkeypatch, capsys):
    monkeypatch.setattr(sc, "_down", lambda _=None: (50_000_000, 5.0))
    monkeypatch.setattr(sc, "_up", lambda _=None: (25_000_000, 2.0))
    assert sc.main([]) == 0
    out = capsys.readouterr().out
    assert "internet download: 30.0 MB/s" in out and "internet upload:   37.5 MB/s" in out and "not measured" in out
