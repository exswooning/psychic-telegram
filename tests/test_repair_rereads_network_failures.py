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


def test_a_bare_forbidden_comment_read_is_a_candidate_and_a_named_refusal_is_not(db):
    """t20, a. -> b., 2 Dec 2026: 44 comment lists answered a bare 403 'Forbidden' and read fine on 7 Dec; nothing retried
    them and the failures held t20's mail. A named refusal (insufficientPermissions) still stays for a person."""
    bare = ("HTTP 403 (forbidden): <HttpError 403 ... returned \"Forbidden\". Details: "
            "\"[{'message': 'Forbidden', 'domain': 'global', 'reason': 'forbidden'}]\">")
    db.log_audit("u@src", "f1", "comment", "FAILED", bare)
    db.log_audit("u@src", "f2", "comment", "FAILED", "The caller does not have permission ('reason': 'insufficientPermissions')")
    assert repair.retry_unreadable_reads(None, db, None)["candidates"] == 1
