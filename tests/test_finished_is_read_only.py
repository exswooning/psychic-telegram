"""Lesson 247: an approved migration was finished in name only. The automatic jobs stopped, but a click, a queued job or a
repair could still write in both Workspaces, dharan.gov.np's live one included (operator, 31 Dec 2026: "make a read only
access no modifications", "no modifications on the new side either"). Approval now makes both sides read-only, at every
request and at every job's start, until it is taken back."""
import google_auth_httplib2
import httplib2
import pytest

import auth
import control_plane_db as cpdb
import domain_guard
import job_admission
import lifecycle
from auth import SourceWriteRefused

OLD, NEW, OPEN = "old.mdharan.com", "dharan.gov.np", "client.example"
FILE = "https://www.googleapis.com/drive/v3/files/f"


@pytest.fixture
def cp(tmp_path, monkeypatch):
    path = str(tmp_path / "migration.db")
    monkeypatch.setenv("MIGRATION_DB", path)
    monkeypatch.setenv("CONTROL_PLANE_DB", path)
    cpdb.apply_migrations(path)
    with cpdb.rw() as c:
        c.executemany("INSERT INTO tenant_configs(account_id, side, domain) VALUES (?,?,?)", [
            (7, "source", OLD), (7, "target", NEW), (13, "source", "s.example"), (13, "target", OPEN)])
        c.execute("INSERT INTO domain_renames(account_id, side, from_domain, to_domain, admin_local, recorded_by) "
                  "VALUES (7, 'target', 'new.mdharan.com', ?, 'info', 'test')", (NEW,))
    for forget in (domain_guard.forget_finished, domain_guard.forget_renames, auth._PROTECTED_SUBJECT_CACHE.clear):
        forget()
    yield path
    domain_guard.forget_finished()
    domain_guard.forget_renames()
    auth._PROTECTED_SUBJECT_CACHE.clear()


class Creds:
    valid = True

    def __init__(self, subject):
        self._subject = subject

    def before_request(self, *a, **k):
        pass


def client(subject, **marks):
    class Google:
        sent = []

        def request(self, uri, method="GET", body=None, headers=None, *a, **k):
            self.sent.append(method)
            return httplib2.Response({"status": "200"}), b"{}"
    google = Google()
    google.sent = []
    http = google_auth_httplib2.AuthorizedHttp(Creds(subject), http=google)
    for k, v in marks.items():
        setattr(http, k, v)
    return http, google


# Every kind of client Bitport has: the engines' own on either side, a sandbox's writable one, a module's own.
CLIENTS = [(f"ward1@{NEW}", {"_bitport_tenant": "target"}), (f"ward1@{OLD}", {"_bitport_source_writes_ok": True}),
           ("ward1@new.mdharan.com", {"_bitport_tenant": "target"}), (f"ward1@{NEW}", {})]


@pytest.mark.parametrize("subject,marks", CLIENTS)
def test_nothing_is_changed_on_either_side_once_approved(cp, subject, marks):
    lifecycle.approve(7, "operator")
    http, google = client(subject, **marks)
    batch = b"--b\nContent-Type: application/http\n\nPATCH /drive/v3/files/f HTTP/1.1\n\n--b--"
    auth._COPY_TARGETS.add("staging")
    try:
        for method, uri, body in (("PATCH", FILE, b'{"name":"x"}'), ("DELETE", FILE, None), ("POST", FILE + "/permissions", b"{}"),
                                  ("POST", FILE + "/copy", b'{"parents":["staging"]}'), ("PUT", FILE, b"x"),
                                  ("POST", "https://gmail.googleapis.com/upload/gmail/v1/users/me/messages/import", b"x"),
                                  ("POST", "https://www.googleapis.com/batch/drive/v3", batch)):
            with pytest.raises(SourceWriteRefused):
                http.request(uri, method, body)
    finally:
        auth._COPY_TARGETS.discard("staging")
    assert google.sent == []


def test_reading_goes_on(cp):
    lifecycle.approve(7, "operator")
    http, google = client(f"ward1@{NEW}", _bitport_tenant="target")
    http.request(FILE)
    http.request("https://www.googleapis.com/calendar/v3/freeBusy", "POST", b"{}")
    http.request("https://www.googleapis.com/batch/drive/v3", "POST", b"GET /drive/v3/files/f HTTP/1.1\n")
    assert google.sent == ["GET", "POST", "POST"]


def test_the_approval_counts_at_once_and_only_until_it_is_taken_back(cp):
    http, google = client(f"ward1@{NEW}", _bitport_tenant="target")
    http.request(FILE, "PATCH", b"{}")                      # still open: the migration writes
    lifecycle.approve(7, "operator")
    with pytest.raises(SourceWriteRefused, match="approved as finished"):
        http.request(FILE, "PATCH", b"{}")
    other, theirs = client(f"a@{OPEN}", _bitport_tenant="target")
    other.request(FILE, "PATCH", b"{}")                     # another client's open migration is not in its way
    lifecycle.undo(7)
    http.request(FILE, "PATCH", b"{}")
    assert google.sent == ["PATCH", "PATCH"] and theirs.sent == ["PATCH"]


def test_a_person_on_another_domain_of_that_workspace_is_covered_and_a_new_migration_there_is_not(cp):
    lifecycle.approve(7, "operator")
    http, google = client("x@second-domain.example", _bitport_account=7, _bitport_tenant="target")
    with pytest.raises(SourceWriteRefused):
        http.request(FILE, "DELETE")
    with cpdb.rw() as c:
        c.execute("INSERT INTO tenant_configs(account_id, side, domain) VALUES (20, 'target', ?)", (NEW,))
    domain_guard.forget_finished()
    fresh, sent = client(f"ward1@{NEW}", _bitport_account=20, _bitport_tenant="target")
    fresh.request(FILE, "PATCH", b"{}")
    old, unsent = client(f"ward1@{NEW}", _bitport_account=7, _bitport_tenant="target")
    with pytest.raises(SourceWriteRefused):
        old.request(FILE, "PATCH", b"{}")
    assert google.sent == unsent.sent == [] and sent.sent == ["PATCH"]


def test_approvals_that_cannot_be_read_hold_every_change_back(cp, monkeypatch):
    lifecycle.approve(7, "operator")
    real = cpdb.ro

    def broken(*a, **k):
        raise RuntimeError("database disk image is malformed")
    monkeypatch.setattr(cpdb, "ro", broken)
    http, google = client(f"a@{OPEN}", _bitport_tenant="target")
    with pytest.raises(SourceWriteRefused, match="could not be read"):
        http.request(FILE, "PATCH", b"{}")
    http.request(FILE)
    monkeypatch.setattr(cpdb, "ro", real)
    http.request(FILE, "PATCH", b"{}")
    assert google.sent == ["GET", "PATCH"]


def test_the_engines_clients_say_whose_migration_they_are(cp, monkeypatch):
    from types import SimpleNamespace
    from google.oauth2 import service_account
    monkeypatch.setattr(service_account.Credentials, "from_service_account_file",
                        classmethod(lambda cls, *a, **k: SimpleNamespace(with_subject=Creds)))
    settings = SimpleNamespace(account_id=7, auth_mode="key", source_auth="admin", target_sa_key="k", source_sa_key="k",
                               source_domain=OLD, target_domain="", source_admin="a@x", target_admin="a@second.example",
                               oauth_token_dir="unused")
    mgr = auth.AuthManager(settings)
    monkeypatch.setattr(mgr, "_scopes", lambda tenant: ["s"])
    monkeypatch.setattr(mgr, "_key_path", lambda tenant: "k")
    lifecycle.approve(7, "operator")
    for change in (lambda: mgr.target_drive("p@second.example").files().delete(fileId="f"),
                   lambda: mgr.directory("target").users().delete(userKey="p@second.example")):
        with pytest.raises(SourceWriteRefused, match="approved as finished"):
            change().execute()


@pytest.mark.parametrize("job", ["delta", "migrate", "mirror", "dms", "full_setup", "provision-users", "link-rewrite", "reset target"])
def test_no_job_that_writes_starts(cp, job):
    lifecycle.approve(7, "operator")
    for start in (job_admission.try_admit, job_admission.adopt_or_admit):
        ok, why = start(7, job, 4242)
        assert not ok and why.startswith(job_admission.FINISHED), (job, why)
    assert job_admission.list_active() == []
    assert job_admission.try_admit(13, job)[0]              # the other client's starts
    lifecycle.undo(7)
    assert job_admission.try_admit(7, "delta")[0]


@pytest.mark.parametrize("job", sorted(job_admission.AFTER_APPROVAL) if hasattr(job_admission, "AFTER_APPROVAL") else [])
def test_what_only_reads_or_takes_the_access_away_still_starts(cp, job):
    lifecycle.approve(7, "operator")
    assert job_admission.try_admit(7, job) == (True, "")


def test_it_is_refused_not_queued(cp, monkeypatch):
    import api_server
    import job_queue
    import webui
    lifecycle.approve(7, "operator")
    queued = []
    monkeypatch.setattr(job_queue, "enqueue", lambda *a, **k: queued.append(a) or {"position": 1})
    ok, detail = api_server._run_admitted(["main.py", "delta"], 7, "delta")
    assert not ok and detail.startswith("Not started: this migration is approved as finished")
    assert api_server._start_repair(7, "a click")[0] is False
    assert webui.launch_or_queue(7, "reset target", ["x"])[0] == "error"
    assert queued == []


def test_a_job_that_was_waiting_when_the_approval_came_never_runs(cp):
    import job_queue
    job_queue.enqueue(7, "delta", {"argv": ["x"], "env": {}, "cwd": ""}, runner="t")
    job_queue.enqueue(13, "delta", {"argv": ["x"], "env": {}, "cwd": ""}, runner="t")
    lifecycle.approve(7, "operator")
    started = []
    job_queue.dispatch_one(lambda aid, name, payload: started.append(aid) or (True, ""), "t")
    assert started == [13]
    with cpdb.ro() as c:
        row = c.execute("SELECT status, detail FROM job_queue WHERE account_id=7").fetchone()
    assert row["status"] == "failed" and row["detail"].startswith(job_admission.FINISHED)


def test_a_run_from_a_terminal_stops_too(cp):
    import main
    lifecycle.approve(7, "operator")
    with pytest.raises(SystemExit, match="approved as finished"), main._registered("delta", 7):
        raise AssertionError("it ran")


def test_the_mirror_ends_with_the_approval(cp):
    import mirror_scheduler
    with cpdb.rw() as c:
        c.executemany("INSERT INTO mirror_settings(account_id, enabled) VALUES (?, 1)", [(7,), (13,)])
    lifecycle.approve(7, "operator")
    assert [p["account_id"] for p in mirror_scheduler.enabled_pairs()] == [13]


def test_a_check_of_a_finished_migration_repairs_nothing(cp, monkeypatch, tmp_path):
    from types import SimpleNamespace
    import verification_repairs
    import verify_sample
    lifecycle.approve(7, "operator")
    monkeypatch.setattr(verification_repairs, "enable", lambda *a, **k: pytest.fail("repairs were switched on"))
    seen = {}
    report = {"coverage": dict.fromkeys(("completion", "usersCompleted", "usersExpected", "servicesCompleted",
                                         "servicesExpected"), 0), "verdict": "PASS", "notes": [],
              "totals": dict.fromkeys(("identical", "checked", "differences", "missing", "errors"), 0), "users": {}}
    monkeypatch.setattr(verify_sample, "run", lambda *a, **k: seen.update(k) or report)
    monkeypatch.setattr(verify_sample, "save", lambda r, base: ("j", "m"))
    said = []
    verify_sample.run_and_save(None, None, SimpleNamespace(account_id=7), progress=said.append, repair_after_user=True)
    assert seen["on_user"] is None and "repairs stay off" in said[0]


def test_when_bitport_last_changed_something_is_on_record(tmp_path):
    from db import MigrationDB
    db = MigrationDB(str(tmp_path / "ledger.db"))
    assert lifecycle.last_change(db.path) is None
    with db.write() as c:
        c.executemany("INSERT INTO audit_log(source_user, item_id, item_type, status, timestamp) VALUES ('a@x', ?, 'file', ?, ?)", [
            ("1", "SUCCESS", "2026-11-30T05:05:21Z"), ("2", "SKIPPED_NO_DOWNLOAD", "2026-12-03T00:00:00Z")])      # a skip changed nothing
    assert lifecycle.last_change(db.path) == "2026-11-30T05:05:21Z"
    with db.write() as c:
        c.execute("CREATE TABLE issue_fix_log (fixed_at TEXT)")
        c.execute("INSERT INTO issue_fix_log VALUES ('2026-12-01T00:00:00Z')")
    assert lifecycle.last_change(db.path) == "2026-12-01T00:00:00Z"
    assert lifecycle.last_change(str(tmp_path / "none.db")) is None
