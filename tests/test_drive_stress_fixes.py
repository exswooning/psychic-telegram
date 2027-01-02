"""Two Drive faults the small-box stress test found (scripts/smallbox_sim.py, 22 Dec 2026)."""
from __future__ import annotations

import collections
import logging

import drive_engine
from tests import fakes
from tests.conftest import SRC_USER, TGT_USER


def test_a_copy_whose_reply_was_lost_is_adopted_not_copied_again(auth, db, settings, identity, quota,
                                                                 monkeypatch):
    """Google made the copy, the reply timed out: the retry finds it by its source ID."""
    settings.transfer_mode = "server_side"
    src = auth.source_drive(SRC_USER)
    src.add_binary("a.pdf", data=b"x" * 2048)
    real, lost = fakes._Call.execute, []

    def execute(self, num_retries=0):
        out = real(self, num_retries)
        if self.name == "files.copy" and not lost:
            lost.append(1)
            raise TimeoutError("The read operation timed out")
        return out
    monkeypatch.setattr(fakes._Call, "execute", execute)

    drive_engine.DriveMigrator(auth, db, settings, SRC_USER, TGT_USER, quota).run()

    names = [f.get("name") for f in auth.target_drive(TGT_USER).store.values()]
    assert lost and names.count("a.pdf") == 1
    assert src.call_count("files.copy") == 1


def test_a_nearly_full_ledger_disk_pauses_new_files_then_goes_on(auth, db, settings, identity, quota,
                                                                monkeypatch, caplog):
    """No copy is started that the ledger could not record; the run waits for room, then finishes."""
    settings.transfer_mode = "server_side"
    auth.source_drive(SRC_USER).add_binary("b.pdf", data=b"x" * 2048)
    free = collections.deque([0, 0])          # full twice, then room
    usage = collections.namedtuple("usage", "total used free")
    monkeypatch.setattr(drive_engine.shutil, "disk_usage",
                        lambda p: usage(1, 1, free.popleft() if free else 1 << 40))
    monkeypatch.setattr(drive_engine.time, "sleep", lambda s: None)

    with caplog.at_level(logging.WARNING, logger=drive_engine.log.name):
        drive_engine.DriveMigrator(auth, db, settings, SRC_USER, TGT_USER, quota).run()

    assert "disk is full" in caplog.text and "room again" in caplog.text
    assert [f.get("name") for f in auth.target_drive(TGT_USER).store.values()].count("b.pdf") == 1
