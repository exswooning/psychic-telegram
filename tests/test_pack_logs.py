import gzip
import os
import time

import pack_logs


def test_old_logs_are_gzipped_and_current_ones_left(tmp_path):
    old = time.time() - 40 * 86400
    files = {"jobs/5/runs/migrate.log": old, "reports/5/gate.json": old, "reports/5/parity-gate-latest.json": old,
             "incidents/feed.log": old, "jobs/5/runs/new.log": time.time(), "reports/5/pic.png": old}
    for rel, t in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("line\n" * 1000)
        os.utime(p, (t, t))
    pack_logs.main(["--root", str(tmp_path)])
    assert gzip.open(tmp_path / "jobs/5/runs/migrate.log.gz").read() == b"line\n" * 1000
    assert (tmp_path / "reports/5/gate.json.gz").exists() and not (tmp_path / "reports/5/gate.json").exists()
    for kept in ("reports/5/parity-gate-latest.json", "incidents/feed.log", "jobs/5/runs/new.log", "reports/5/pic.png"):
        assert (tmp_path / kept).exists(), kept
