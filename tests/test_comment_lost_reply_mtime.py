"""F-lost, 28 Nov 2026: a comment whose create reply was lost returned 0 writes, so the file's modifiedTime was
neither restored nor re-checked after Drive re-stamped it, and the copy kept the run's time."""
import drive_engine


def test_a_failed_comment_sync_counts_as_a_possible_write(monkeypatch):
    import migration_comments

    def lost(*a, **k):
        raise ConnectionResetError("failpoint drive.comment.created@2: reply lost")
    monkeypatch.setattr(migration_comments, "reconcile", lost)
    m = drive_engine.DriveMigrator.__new__(drive_engine.DriveMigrator)
    m.settings = type("S", (), {"dry_run": False})()
    m.source_user = "u@src.test"
    logged = []
    m.db = type("D", (), {"log_audit": lambda self, *a, **k: logged.append(a)})()
    m._has_no_comments_api = lambda sid: False
    assert m._sync_comments("src-file", "tgt-file") == 1
    assert logged and logged[0][3] == "FAILED"


def test_a_refusal_before_any_write_is_not_counted(monkeypatch):
    import migration_comments
    monkeypatch.setattr(migration_comments, "reconcile",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("Comment repair requires an exact mapped target file")))
    m = drive_engine.DriveMigrator.__new__(drive_engine.DriveMigrator)
    m.settings = type("S", (), {"dry_run": False})()
    m.source_user = "u@src.test"
    m.db = type("D", (), {"log_audit": lambda self, *a, **k: None})()
    m._has_no_comments_api = lambda sid: False
    assert m._sync_comments("src-file", "tgt-file") == 0


def test_a_late_check_that_found_a_restamp_checks_again_until_nothing_moved(monkeypatch):
    """F-lost on the VM (28 Nov 2026): Drive re-stamped a commented PDF 8 minutes after its comment, after the
    single late check had already run; the next round puts it back."""
    import time as T
    m = drive_engine.DriveMigrator.__new__(drive_engine.DriveMigrator)
    m.settings = type("S", (), {"dry_run": False, "mtime_settle_sec": 0, "mtime_recheck_rounds": 3})()
    m.source_user = "u@src.test"
    m._mtime_checks = [("t1", "2026-11-22T18:24:03.894Z", T.time() - 10)]
    reads = iter(["2026-11-28T11:45:00.000Z", "2026-11-28T11:51:09.000Z", "2026-11-22T18:24:03.894Z"])
    writes = []

    class Req:
        def __init__(self, fn): self.fn = fn
        def execute(self): return self.fn()

    class Files:
        def get(self, **k): return Req(lambda: {"modifiedTime": next(reads)})
        def update(self, **k): writes.append(k["body"]["modifiedTime"]); return Req(lambda: {"id": "t1"})

    m.tgt = type("T", (), {"files": lambda self: Files()})()
    m._retry = lambda fn, **k: fn()
    m._bump = lambda *a, **k: None
    m._verify_modified_times()
    assert writes == ["2026-11-22T18:24:03.894Z", "2026-11-22T18:24:03.894Z"]      # two rounds put it back, the third read clean


def test_a_migrator_used_outside_a_run_tracks_and_checks_late_restores(settings):
    """VM re-runs, 29 Nov 2026: the repairs' DriveMigrator never ran run(), had no _mtime_checks, recorded no late
    restore and raised AttributeError in _verify_modified_times."""
    from drive_engine import DriveMigrator
    dm = DriveMigrator.__new__(DriveMigrator)
    DriveMigrator.__init__(dm, None, None, settings, "u@src", "u@tgt", None)
    assert dm._mtime_checks == []
    settings.dry_run = True
    dm._verify_modified_times()                       # no AttributeError; nothing to check
