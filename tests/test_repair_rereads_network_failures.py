"""P3.7 run 14: three comments failed in a two-minute DNS drop; repair re-read only 404s, so they stayed failed."""
import repair
from db import MigrationDB


def test_a_comment_failed_by_the_network_is_a_candidate(tmp_path):
    db = MigrationDB(str(tmp_path / "l.db"))
    db.log_audit("u@a.test", "F1", "comment", "FAILED", "Unable to find the server at www.googleapis.com")
    db.log_audit("u@a.test", "F2", "comment", "FAILED", f"{repair.NOT_FOUND}")
    db.log_audit("u@a.test", "F3", "comment", "FAILED", "The caller does not have permission")
    assert repair.retry_unreadable_reads(None, db, None)["candidates"] == 2


def test_a_comment_whose_reply_was_lost_is_reconciled_by_the_repair(db):
    """err:run.reply_lost (VM, 29 Nov 2026): a re-run of the pass skips the mapped file, so the comment stayed FAILED;
    the repair re-syncs that file's comments, which reconciles the earlier attempt."""
    import repair
    db.log_audit("u@src", "f1", "comment", "FAILED", "failpoint drive.comment.created@1: reply lost")
    db.log_audit("u@src", "f2", "comment", "FAILED", "HTTP 403 something permanent")
    assert repair.retry_unreadable_reads(None, db, None)["candidates"] == 1
