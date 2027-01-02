"""status_view: where a migration stands, in plain words, from the ledger alone. Every number a count of rows, the chart's
points real timestamps, no dates for what has not happened, and nothing about HOW the work is done unless asked for."""
import asyncio
import json

import pytest

import api_server as A
import status_view as S
from config import NO_SERVICE
from db import MigrationDB, bulk_seed_identities

USERS = [f"u{i}@a.test" for i in range(1, 6)]


@pytest.fixture
def sdb(tmp_path):
    d = MigrationDB(str(tmp_path / "ledger.db"))
    bulk_seed_identities(d, [(u, u.replace("@a.", "@b.")) for u in USERS])
    for u in USERS[:2]:
        d.set_identity_status(u, "DONE", "")
        d.mark_services_done(u, {"drive", "contacts", "tasks"})
    d.set_identity_status(USERS[2], "RUNNING", "")
    d.set_identity_status(USERS[3], "FAILED", "acceptance: failed -- open findings: 3 A source file has no copy")
    d.conn.executemany(
        "INSERT INTO id_mapping(source_user, source_id, target_id, type, created_at) VALUES (?,?,?,?,?)",
        [("u1@a.test", "f1", "t1", "file", "2026-12-01T10:05:00Z"), ("u1@a.test", "d1", "t2", "folder", "2026-12-01T10:40:00Z"),
         ("u2@a.test", "f2", "t3", "file", "2026-12-02T09:00:00Z"), ("u3@a.test", "f3", "t4", "file", "2026-12-02T11:00:00Z")])
    d.conn.commit()
    yield d
    d.close()


def test_the_counts_and_headline_are_the_ledgers_own(sdb):
    out = S.build(sdb)
    assert out["accounts"] == {"total": 5, "moved": 2, "running": 1, "secondPass": 1, "waiting": 1}
    assert out["counts"] == {"files": 3, "folders": 1, "emails": 0}
    assert out["headline"]["state"] == "on_track"                      # one is still running
    assert [a["user"] for a in out["attention"]] == ["u4"] and out["attention"][0]["note"] == "Some files still need migrating"
    by = {r["user"]: r for r in out["accountList"]}
    assert by["u1"]["status"] == "Migrated" and by["u3"]["note"] == "Being migrated now" and by["u5"]["status"] == "Waiting"


def test_with_no_job_running_nobody_is_being_migrated_now(sdb):
    """A run that died leaves its people RUNNING: an approved migration read '2 being migrated now' weeks later (28 Dec 2026)."""
    out = S.build(sdb, active=False)
    assert out["accounts"] == {"total": 5, "moved": 2, "running": 0, "secondPass": 1, "waiting": 2}
    assert out["headline"]["state"] == "attention"
    u3 = next(r for r in out["accountList"] if r["user"] == "u3")
    assert u3["status"] == "Waiting" and u3["note"] != "Being migrated now"


def test_progress_counts_a_user_when_their_last_file_landed_not_when_a_later_pass_touched_them(sdb):
    pts = S.build(sdb)["progress"]
    assert pts == [{"at": "2026-12-01T10:00:00Z", "done": 1}, {"at": "2026-12-02T09:00:00Z", "done": 2}]   # u3 is not DONE


def test_stages_say_how_far_each_part_is_and_never_guess_a_date(sdb):
    st = {s["key"]: s for s in S.build(sdb)["stages"]}
    assert (st["files"]["done"], st["files"]["total"], st["files"]["state"]) == (2, 5, "active")
    assert st["extras"]["state"] == "next" and "calendar 0 of 5" in st["extras"]["detail"]           # no calendar yet
    assert st["mail"]["detail"] == "Not counted yet" and st["checks"]["state"] == "next"
    assert st["signoff"]["state"] == "next"
    blob = json.dumps(S.build(sdb)).lower()
    assert not any(w in blob for w in ("\"eta\"", "estimate", "expected", "finish by", "will finish"))


def test_mail_and_checks_come_from_their_own_records(sdb):
    sdb.conn.execute("CREATE TABLE IF NOT EXISTS mail_count_checks (checked_at TEXT NOT NULL, report TEXT NOT NULL)")
    sdb.conn.execute("INSERT INTO mail_count_checks VALUES (?,?)", ("2026-12-04T00:00:00Z", json.dumps({"users": [
        {"source": "u1@a.test", "verdict": "COUNTS_MATCH", "targetMessages": 10},
        {"source": "u2@a.test", "verdict": "SOURCE_DUPLICATES", "targetMessages": 5},
        {"source": "u3@a.test", "verdict": "TARGET_SHORT", "targetMessages": 1}]})))
    for u, svc, verdict in (("u1@a.test", "drive", "IDENTICAL"), ("u1@a.test", "gmail", "EMPTY"), ("u2@a.test", "drive", "DIFFERENCES")):
        sdb.conn.execute("INSERT INTO user_verification(source_user, service, verified_at, verdict, payload) VALUES (?,?,?,?,?)",
                         (u, svc, "2026-12-05T00:00:00Z", verdict, "{}"))
    sdb.conn.commit()
    out = S.build(sdb)
    st = {s["key"]: s for s in out["stages"]}
    assert (st["mail"]["done"], st["mail"]["total"]) == (2, 5) and out["counts"]["emails"] == 16     # the short one has 1 there
    assert (st["checks"]["done"], st["checks"]["total"]) == (1, 5)                 # u2 has a difference


def test_all_moved_and_approved_headlines(sdb):
    for u in USERS:
        sdb.set_identity_status(u, "DONE", "")
        sdb.mark_services_done(u, {"drive", "contacts", "tasks", "calendar"})
    sdb.conn.execute("CREATE TABLE IF NOT EXISTS mail_count_checks (checked_at TEXT NOT NULL, report TEXT NOT NULL)")
    sdb.conn.execute("INSERT INTO mail_count_checks VALUES (?,?)", ("2026-12-04T00:00:00Z", json.dumps(
        {"users": [{"source": u, "verdict": "COUNTS_MATCH", "targetMessages": 1} for u in USERS]})))
    for u in USERS:
        sdb.conn.execute("INSERT INTO user_verification(source_user, service, verified_at, verdict, payload) VALUES (?,?,?,?,?)",
                         (u, "drive", "2026-12-05T00:00:00Z", "IDENTICAL", "{}"))
    sdb.conn.commit()
    assert S.build(sdb)["headline"]["state"] == "all_moved"
    assert S.build(sdb, approved_at="2026-12-09T00:00:00Z")["headline"]["state"] == "approved"


def test_a_failure_in_the_ledger_never_reaches_the_page_as_technical_text(sdb):
    blob = json.dumps(S.build(sdb))
    assert "acceptance" not in blob and "findings" not in blob
    assert S.plain_note("drive: no access; acceptance: failed", "FAILED") == "The new account was not ready; the next run tries it again"
    assert "switched on and has a licence" in S.plain_note("anything", "BLOCKED")          # what to do, not "something outside"


def test_activity_names_only_the_plain_kinds_of_run():
    runs = [{"jobName": "migrate", "startedAt": "2026-12-06T09:43:00Z", "finishedAt": None, "rc": None, "running": True},
            {"jobName": "seed", "startedAt": "x", "finishedAt": "y", "rc": 0, "running": False},
            {"jobName": "dms", "startedAt": "a", "finishedAt": "2026-12-05T00:00:00Z", "rc": 0, "running": False},
            {"jobName": "migrate", "startedAt": "a", "finishedAt": "2026-12-04T00:00:00Z", "rc": -2, "running": False}]
    assert [a["text"] for a in S._activity(runs)] == ["Files and data transfer is running", "Email transfer finished",
                                                      "Files and data transfer was paused"]


def test_only_a_superadmin_gets_the_operator_panel(sdb, monkeypatch):
    monkeypatch.setattr(A, "_require_account_access", lambda aid, op: None)
    monkeypatch.setattr(A, "_account_db_path", lambda aid: sdb.path if hasattr(sdb, "path") else sdb.db_path)
    monkeypatch.setattr(A, "_account_jobs", lambda aid: [{"job_name": "migrate", "pid": 9, "started_at": "t"}])
    monkeypatch.setattr(A.accounts_auth, "get_tenant_config", lambda aid, side: {"domain": f"{side}.test"})
    monkeypatch.setattr(A.accounts_auth, "get_account", lambda aid: {"name": "Himal Traders"})
    import lifecycle
    import run_watch
    monkeypatch.setattr(lifecycle, "state", lambda aid: {})
    monkeypatch.setattr(run_watch, "list_runs", lambda aid, limit=60: [])
    monkeypatch.setattr(run_watch, "list_incidents", lambda st=None, account_id=None, limit=100:
                        [{"id": 7, "kind": "x", "title": "T", "severity": "warn", "status": st}] if st == "open" else [])
    import estimate
    monkeypatch.setattr(estimate, "for_account", lambda aid, path: {
        "scan": {"files": 10, "folders": 0, "messages": 0}, "hours": {"drive": 10.0, "mail": 0.0}})
    client = A.Operator(name="client", role="viewer", account_id=5)
    boss = A.Operator(name="boss", role="admin", account_id=5, is_superadmin=True)
    plain = asyncio.run(A.migration_status(5, client))
    full = asyncio.run(A.migration_status(5, boss))
    assert "internal" not in plain and plain["source"] == "source.test" and plain["client"] == "Himal Traders"
    assert full["internal"]["jobs"][0]["pid"] == 9 and full["internal"]["incidents"][0]["id"] == 7
    assert full["internal"]["capSchedule"]["batches"] == []
    assert full["accounts"]["running"] == 1 and full["hoursLeft"] == 6.0       # 4 of the 10 scanned are over
    monkeypatch.setattr(A, "_account_jobs", lambda aid: [])
    stopped = asyncio.run(A.migration_status(5, client))
    assert stopped["accounts"]["running"] == 0 and "hoursLeft" not in stopped


def test_a_finished_account_with_file_records_counts_as_moved_even_with_no_service_note(sdb):
    """55 finished accounts on a. -> b. had no 'drive' in their service list: the page read 233 of 300 beside 288 moved."""
    sdb.set_identity_status("u3@a.test", "DONE", "")             # no mark_services_done: an old ledger
    st = {s["key"]: s for s in S.build(sdb)["stages"]}
    assert st["files"]["done"] == 3                              # u1, u2 by their note; u3 by its file record


def test_each_accounts_newest_mail_check_wins_across_every_report(sdb):
    sdb.conn.execute("CREATE TABLE IF NOT EXISTS mail_count_checks (checked_at TEXT NOT NULL, report TEXT NOT NULL)")
    sdb.conn.execute("INSERT INTO mail_count_checks VALUES (?,?)", ("2026-12-04T00:00:00Z", json.dumps({"users": [
        {"source": u, "verdict": "COUNTS_MATCH", "targetMessages": 2} for u in USERS]})))
    sdb.conn.execute("INSERT INTO mail_count_checks VALUES (?,?)", ("2026-12-05T00:00:00Z", json.dumps({"users": [   # a small later check
        {"source": "u1@a.test", "verdict": "TARGET_SHORT", "targetMessages": 1}]})))
    sdb.conn.commit()
    out = S.build(sdb)
    st = {s["key"]: s for s in out["stages"]}
    assert (st["mail"]["done"], st["mail"]["total"]) == (4, 5) and out["counts"]["emails"] == 9


def test_a_complete_identical_check_counts_a_mailbox_with_a_stale_count_as_moved(sdb):
    # a. -> b., 13 Dec 2026: "Email 295 of 300" from 5 stale count verdicts while all 5 mailboxes were identical.
    sdb.conn.execute("CREATE TABLE IF NOT EXISTS mail_count_checks (checked_at TEXT NOT NULL, report TEXT NOT NULL)")
    sdb.conn.execute("INSERT INTO mail_count_checks VALUES (?,?)", ("2026-12-04T00:00:00Z", json.dumps(
        {"users": [{"source": "u1@a.test", "verdict": "TARGET_SHORT", "targetMessages": 9}]})))
    sdb.conn.execute("INSERT INTO user_verification(source_user, service, verified_at, verdict, payload) VALUES (?,?,?,?,?)",
                     ("u1@a.test", "gmail", "2026-12-05T00:00:00Z", "IDENTICAL", "{}"))
    sdb.conn.commit()
    assert {s["key"]: s for s in S.build(sdb)["stages"]}["mail"]["done"] == 1


def test_the_check_stage_and_each_account_come_from_the_parity_gate(sdb):
    gate = {"verdict": "NOT_PARITY", "users": 5, "usersAtParity": 4, "asOf": "2026-12-13T09:42:30Z",
            "perUser": {u: ("NOT_PARITY" if u == "u2@a.test" else "PARITY") for u in USERS},
            "accepted": [{"kind": "calendar.cancelled_on_source"}] * 3, "unverified": [],
            "differences": [{"user": "u2@a.test", "kind": "drive.native_structure", "how": "person"}] * 2}
    out = S.build(sdb, gate=gate)
    st = {s["key"]: s for s in out["stages"]}["checks"]
    assert (st["title"], st["done"], st["total"]) == ("Checking that both sides match", 4, 5) and "3 difference(s) you accepted" in st["detail"]
    assert out["check"]["theirs"] == 0 and "changed in their new accounts" not in st["detail"]
    more = S.build(sdb, gate={**gate, "theirs": 7})
    assert more["check"]["theirs"] == 7 and "7 item(s) that people changed in their new accounts" in next(
        s for s in more["stages"] if s["key"] == "checks")["detail"]
    left = out["check"]["left"]
    assert left[0]["accounts"] == ["u2"] and left[0]["items"] == 2 and left[0]["who"] == "Needs you"
    assert left[0]["title"] != "drive.native_structure"                       # the plain title, not the id
    assert "Compare the old and the new version" in left[0]["todo"]           # and what to do about it
    by = {r["user"]: r for r in out["accountList"]}
    assert by["u1"]["check"] == "Matches" and by["u2"]["check"] == "Needs a look" and by["u2"]["checkNote"] == left[0]["title"]


def test_every_kind_only_a_person_can_clear_says_what_to_do_in_plain_words():
    """They showed "The target already holds this Message-ID with other content" and no way on (lesson 191)."""
    import known_issues as k
    by_hand = {row[0] for row in [*k.ISSUES, *k.RUN_KINDS] if not row[-1]}
    assert by_hand and by_hand == set(k.PLAIN), "a kind with auto=False needs a PLAIN entry (and only those have one)"
    for kind, (title, todo) in k.PLAIN.items():
        said = f"{title}. {todo}".lower()
        assert len(todo) > 10 and not title.endswith("."), kind
        assert not [w for w in ("dms", " api", "ledger", "target", "source", "mapping", "scope", "engine", "delta", "message-id",
                                "repair", "operator", ".py") if w in said], (kind, said)


def test_an_empty_ledger_is_not_on_track(tmp_path):
    d = MigrationDB(str(tmp_path / "empty.db"))
    try:
        assert S.build(d)["headline"]["state"] == "empty"
    finally:
        d.close()


@pytest.mark.parametrize("n, says", [(1, "1 person is left out. It goes on by itself once they are back."),
                                     (2, "2 people are left out. It goes on by itself once one of them is back.")])
def test_everybody_left_out_for_now_is_no_empty_migration(tmp_path, n, says):
    """Two people, one signed out and the other's new account deleted: the page said that nobody was in this migration yet and
    offered to set it up (lesson 304)."""
    d = MigrationDB(str(tmp_path / "ledger.db"))
    try:
        bulk_seed_identities(d, [(u, u.replace("@a.", "@b.")) for u in USERS[:n]])
        d.conn.execute("UPDATE identity_map SET status='DONE', services_done='drive', entity_type='left', notes='was deleted'")
        d.conn.commit()
        out = S.build(d)
        assert out["headline"] == {"state": "on_track", "text": f"Nobody can be migrated right now: {says}"}
        assert out["accounts"]["moved"] == out["accounts"]["total"] == n                  # what they have is still there
        assert [(r["status"], r["note"]) for r in out["accountList"]] == [("Left out", "was deleted")] * n
        assert S.build(d, approved_at="2026-12-31T00:00:00Z")["headline"]["state"] == "approved"
    finally:
        d.close()


def _all_done(d):
    for u in USERS:
        d.set_identity_status(u, "DONE", "")
        d.mark_services_done(u, {"drive", "contacts", "tasks", "calendar"})


def _mail(d, users):
    d.conn.execute("CREATE TABLE IF NOT EXISTS mail_count_checks (checked_at TEXT NOT NULL, report TEXT NOT NULL)")
    d.conn.execute("INSERT INTO mail_count_checks VALUES (?,?)", ("2026-12-18T00:00:00Z", json.dumps({"users": users})))
    d.conn.commit()


PARITY = {"verdict": "PARITY", "users": 5, "usersAtParity": 5, "asOf": "2026-12-27T00:00:00Z"}


def test_a_stopped_migration_never_reads_as_under_way(sdb):
    """A beginner could not tell a stopped migration from a running one (28 Dec 2026, lesson 191)."""
    out = S.build(sdb, active=False)
    assert out["running"] is False and out["headline"]["state"] == "attention"
    assert out["headline"]["text"] == "Nothing is running now. 2 of 5 people are migrated; 1 could not be finished."
    out = S.build(sdb)
    assert out["running"] is True and out["headline"]["text"] == "The migration is under way. 1 person will need another try."


def test_a_schedule_asleep_at_the_daily_limit_is_a_pause_not_a_stop(sdb):
    import cap_schedule
    cap_schedule.ensure_tables(sdb)
    cap_schedule._put(sdb, "wake_at", "2026-12-28T10:00:00Z")
    out = S.build(sdb, active=False)
    assert out["headline"] == {"state": "on_track", "text": "The migration is taking a planned pause. It carries on by itself."}
    assert out["wakeAt"] == "2026-12-28T10:00:00Z"
    cap_schedule._put(sdb, "paused", "1")                       # a person paused it: it does not carry on by itself
    assert S.build(sdb, active=False)["headline"]["state"] == "attention"


def test_the_domain_switch_comes_before_the_approval(sdb):
    """Approving ends the catch-ups and starts the clock on Bitport's access: never named as next while the domain has
    still to change over (infinex, 28 Dec 2026)."""
    _all_done(sdb)
    _mail(sdb, [{"source": u, "verdict": "COUNTS_MATCH", "targetMessages": 1} for u in USERS])
    due = S.build(sdb, gate=PARITY, active=False, switch="due")
    assert due["headline"]["text"].endswith("Next: the domain switch, then your approval.")
    assert [s["key"] for s in due["stages"]][-2:] == ["switch", "signoff"] and due["stages"][-2]["state"] == "next"
    done = S.build(sdb, gate=PARITY, active=False, switch="done")
    assert done["headline"]["text"].endswith("Next: your approval.") and done["stages"][-2]["state"] == "done"
    assert "switch" not in [s["key"] for s in S.build(sdb, gate=PARITY, active=False)["stages"]]      # it keeps its domain
    assert "switch" not in [s["key"] for s in S.build(sdb, approved_at="x", switch="due")["stages"]]


def test_everyone_migrated_but_email_not_confirmed_is_said_so(sdb):
    _all_done(sdb)
    _mail(sdb, [{"source": u, "verdict": "COUNTS_MATCH" if u != USERS[0] else "TARGET_SHORT", "targetMessages": 1} for u in USERS])
    head = S.build(sdb, active=False)["headline"]
    assert head == {"state": "all_moved", "text": "Everyone is migrated. Not confirmed yet: email for 1 person."}


@pytest.mark.parametrize("who, gate, says", [
    (["u6@a.test", "u7@a.test"], PARITY, "Nobody has their Drive in the old Workspace, so none of it was migrated. Everything else is migrated and "
                                         "matches on both sides. Next: your approval."),
    (USERS, PARITY, "Everything is migrated and matches on both sides. Next: your approval. Nobody has their Drive in the old Workspace any "
                    "more: what is new there is no longer migrated."),
    (USERS[:4], PARITY, "Everything is migrated and matches on both sides. Next: your approval."),      # one still has it
])
def test_what_nobody_has_in_the_old_workspace_is_in_the_headline(sdb, who, gate, says):
    """An old Workspace that was no longer paid for read "Everything is migrated", and what came after was never read (lesson 315)."""
    if who[0] not in USERS:      # two others, who never had a Drive there
        sdb.conn.execute("DELETE FROM identity_map")
        sdb.conn.execute("DELETE FROM id_mapping")
        bulk_seed_identities(sdb, [(u, u.replace("@a.", "@b.")) for u in who])
        for u in who:
            sdb.set_identity_status(u, "DONE", "")
            sdb.mark_services_done(u, {"contacts", "tasks", "calendar"})
    else:
        _all_done(sdb)
        for u in USERS:
            sdb.record_mapping(u, f"own-{u}", f"new-{u}", "file")
    for u in who:
        sdb.log_audit(u, u, "drive", NO_SERVICE, "")
    people = who if who[0] not in USERS else USERS
    _mail(sdb, [{"source": u, "verdict": "COUNTS_MATCH", "targetMessages": 1} for u in people])
    out = S.build(sdb, gate={**gate, "users": len(people), "usersAtParity": len(people)}, active=False)
    assert out["headline"] == {"state": "all_moved", "text": says}
    note = {r["user"]: r["note"] for r in out["accountList"]}
    assert note[who[0].split("@")[0]].startswith("Their old account has no Drive")


def test_new_mail_on_top_is_migrated_mail_all_the_same_and_never_counted_as_it(sdb):
    """creative@designzgenius had 9 new emails after the switch: Home dropped all 16,641 and said "Email 1 of 2"."""
    _mail(sdb, [{"source": USERS[0], "verdict": "TARGET_HAS_EXTRAS", "sourceMessages": 16632, "targetMessages": 16641}])
    out = S.build(sdb)
    assert {s["key"]: s for s in out["stages"]}["mail"]["done"] == 1 and out["counts"]["emails"] == 16632


def test_before_a_first_count_the_emails_are_what_the_ledger_says_arrived(sdb):
    from config import DELIVERED_BY_DMS
    for i, st in enumerate(("SUCCESS", DELIVERED_BY_DMS, DELIVERED_BY_DMS, "FAILED", "SKIPPED_NO_DRIVE_LINK")):
        sdb.log_audit(USERS[1], f"m{i}", "message", st, "")
    _mail(sdb, [{"source": USERS[0], "verdict": "COUNTS_MATCH", "sourceMessages": 10, "targetMessages": 10}])
    assert S.counts(sdb)["emails"] == 13 == S.counts(sdb.conn)["emails"]       # the report hands over a bare connection


def test_the_page_says_a_domain_switch_is_due_for_a_new_workspace_on_a_subdomain(sdb, monkeypatch):
    import cutover
    import lifecycle
    import run_watch
    monkeypatch.setattr(A, "_require_account_access", lambda aid, op: None)
    monkeypatch.setattr(A, "_account_db_path", lambda aid: sdb.path)
    monkeypatch.setattr(A, "_account_jobs", lambda aid: [])
    monkeypatch.setattr(lifecycle, "state", lambda aid: {})
    monkeypatch.setattr(run_watch, "list_runs", lambda aid, limit=60: [])
    monkeypatch.setattr(cutover, "switch", lambda aid: None)
    me = A.Operator(name="c", role="viewer", account_id=5)

    def stages(source, target):
        monkeypatch.setattr(A.accounts_auth, "get_tenant_config", lambda aid, side: {"domain": source if side == "source" else target})
        return {s["key"]: s["state"] for s in asyncio.run(A.migration_status(5, me))["stages"]}
    assert stages("x.example", "i.x.example")["switch"] == "next"
    assert "switch" not in stages("x.example", "y.example")
    monkeypatch.setattr(cutover, "switch", lambda aid: {"appliedAt": "2026-12-17T15:40:00Z"})
    assert stages("old.x.example", "x.example")["switch"] == "done"
