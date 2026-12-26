import json

import sampler as S


def test_sampler_derives_cpu_and_interface_rates_and_appends_jsonl(tmp_path):
    cpu = iter([(100, 50), (200, 100)])
    network = iter([(1000, 2000), (1500, 4000)])
    clock = iter([10.0, 15.0])
    sample = S.Sampler("wlp2s0", cpu_reader=lambda: next(cpu),
                       network_reader=lambda _iface: next(network),
                       clock=lambda: next(clock))
    output = tmp_path / "box.jsonl"
    assert S.sample_to_file(str(output), interval=5, count=2, sampler=sample,
                            sleep=lambda _seconds: None) == 2
    rows = [json.loads(line) for line in output.read_text().splitlines()]
    assert rows[0]["network"]["tx_bytes_per_sec"] is None
    assert rows[1]["cpu"]["busy_pct"] == 50.0
    assert rows[1]["network"]["rx_bytes_per_sec"] == 100.0
    assert rows[1]["network"]["tx_bytes_per_sec"] == 400.0
    assert rows[1]["network"]["bytes_per_sec"] == 500.0


def test_cpu_reader_parses_linux_aggregate_without_counting_guest_twice(tmp_path):
    stat = tmp_path / "stat"
    stat.write_text("cpu 10 2 5 30 3 1 1 0 7 2\ncpu0 5 1 3 15 1 0 1 0\n")
    assert S.read_cpu_counters(str(stat)) == (52, 33)


def test_interface_reader_names_missing_interface(tmp_path):
    try:
        S.read_interface_counters("wlp2s0", str(tmp_path))
    except OSError as exc:
        assert "wlp2s0" in str(exc)
    else:
        raise AssertionError("missing interface must be an actionable error")




def test_a_dated_output_rolls_each_utc_day_and_prunes_old_files(tmp_path):
    """Lesson 119: the sampler ran by hand, so infinexcreation.com's run (26 Dec 2026) had no samples. Always on,
    it writes one file per UTC day and keeps 30 days."""
    import os
    import sampler as S
    old = tmp_path / "sampler-20261101.jsonl"
    old.write_text("{}\n")
    os.utime(old, (0, 0))
    times, at = [86400 * 20000 + 10, 86400 * 20001 + 5], [0]       # two different UTC days

    class Fixed(S.Sampler):
        def sample(self):
            return {"timestamp": self.clock()}
    s = Fixed("eth0", clock=lambda: times[at[0]])
    n = S.sample_to_file(str(tmp_path / "sampler-%Y%m%d.jsonl"), interval=1, count=2, sampler=s,
                         sleep=lambda _: at.__setitem__(0, at[0] + 1))
    assert n == 2 and not old.exists()
    assert len([p for p in tmp_path.iterdir() if p.name.startswith("sampler-")]) == 2
