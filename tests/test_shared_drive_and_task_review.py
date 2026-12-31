"""Bugs the 27 Dec 2026 code review found in shared drives and tasks (lesson 165)."""
import tasks_engine
from resilience import PermanentAPIError
from shared_drives import SharedDriveMigrator
from tests.conftest import SRC_USER, TGT_USER
from tests.fakes import http_error


class _Do:
    def __init__(self, fn):
        self.execute = fn


def test_a_drive_whose_members_answer_late_is_read_and_a_refusal_is_on_record(auth, db, settings, identity):
    sd = SharedDriveMigrator(auth, db, settings, SRC_USER, TGT_USER)
    answers = [http_error(503, "backendError"), {"permissions": [
        {"type": "user", "role": "organizer", "emailAddress": SRC_USER}]}]

    class Perms:
        def permissions(self):
            return self

        def list(self, **kw):
            def run():
                got = answers.pop(0) if answers else http_error(403, "forbidden")
                if isinstance(got, Exception):
                    raise got
                return got
            return _Do(run)
    auth.source_drive = lambda user: Perms()
    assert sd.reader_for("drv-1", "Finance") == SRC_USER                  # one hiccup no longer loses the drive
    assert sd.reader_for("drv-1", "Finance") is None
    row = db.get_audit(sd.admin_user, "drv-1", "shared_drive")
    assert row["status"] == "FAILED" and "members could not be listed" in row["error_message"]


def test_a_member_refused_on_one_drive_is_not_hidden_by_the_next(auth, db, settings, identity):
    sd = SharedDriveMigrator(auth, db, settings, SRC_USER, TGT_USER)
    refuse = {"tgt-a"}

    class Target:
        def permissions(self):
            return self

        def create(self, fileId, **kw):
            def run():
                if fileId in refuse:
                    raise PermanentAPIError("HTTP 403 (cannotShare)")
                return {}
            return _Do(run)
    auth.target_drive = lambda user: Target()
    sd._members = lambda drive_id, *a: ([] if a else [{"type": "user", "role": "writer", "emailAddress": SRC_USER}])
    sd._sync_members("src-a", "tgt-a", "A")
    sd._sync_members("src-b", "tgt-b", "B")
    failed = lambda: [r[0] for r in db.conn.execute("SELECT item_id FROM audit_log WHERE status='FAILED'")]  # noqa: E731
    assert failed() == [f"src-a:{TGT_USER}"]
    refuse.clear()
    sd._sync_members("src-a", "tgt-a", "A")
    assert failed() == []


def _tasks(auth, db, settings, listed):
    m = object.__new__(tasks_engine.TasksMigrator)
    m.db, m.settings, m.source_user, m.stats = db, settings, SRC_USER, {"failed": 0, "skipped": 0, "updated": 0, "tasks": 0}
    m._iter_tasks = lambda list_id, client=None: iter([] if client else listed)
    m.limiter = type("L", (), {"acquire": lambda self: None})()
    m.tgt = None
    return m


def test_a_subtask_is_never_left_out_without_a_word(auth, db, settings, identity):
    listed = [{"id": "p", "title": "Parent"}, {"id": "c", "title": "Child", "parent": "p"},
              {"id": "o", "title": "Orphan", "parent": "not-listed"}]
    m = _tasks(auth, db, settings, listed)
    made = []

    def create(task, tgt_list, parent, previous=None):
        if task["id"] == "p":
            return None                                     # refused
        made.append((task["id"], parent))
        return "t-" + task["id"]
    m._create_task = create
    m._migrate_tasks("l", "tl")
    assert made == [("o", None)]
    assert db.get_audit(SRC_USER, "c", "task")["status"] == "FAILED"


def test_a_cleared_due_date_and_note_reach_the_copy(auth, db, settings, identity):
    m = _tasks(auth, db, settings, [])
    sent = []
    m.tgt = type("T", (), {"tasks": lambda self: self, "patch": lambda self, **kw: _Do(lambda: sent.append(kw["body"]) or {})})()
    m._patch_existing("s", "t", {"title": "Call", "status": "needsAction", "updated": "2026-12-02T00:00:00Z"}, "tl")
    assert sent == [{"title": "Call", "status": "needsAction", "notes": "", "due": None, "completed": None}]
