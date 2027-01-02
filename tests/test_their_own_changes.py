"""What somebody changes themselves in their new account is no fault of the migration (lesson 326): the check sets it apart. What
Bitport owes, and what cannot be told, stays a finding."""
import json
from types import SimpleNamespace

import pytest

import account_in_use
import link_rewrite
import parity_gate
import people_left
import verification_repairs as R
import verify_sample as V
from reset_drive_ledger import reset_service_ledger
from tests.conftest import SRC_USER, TGT_USER
from tests.test_account_in_use import _signs_in, run  # noqa: F401

SERVICES = ("drive", "gmail", "calendar", "contacts", "tasks")
LATER = "2099-01-02T00:00:00.000Z"
CLIENT, BOB = "client@x.com", "bob@tenantb.com"


def _mail(n, when="Mon, 3 Jun 2019 10:00:00 +0000"):
    return f"Message-ID: <m{n}@x.com>\r\nFrom: {CLIENT}\r\nTo: {SRC_USER}\r\nDate: {when}\r\nSubject: n{n}\r\n\r\nbody {n}\r\n".encode()


@pytest.fixture
def k(auth, db, settings, run):  # noqa: F811
    """Alice has one of everything in the old account (o) and the new one (n). `check` is a whole check, saved."""
    settings.migrate_comments = True
    o, n = (SimpleNamespace(**{api: getattr(auth, f"{side}_{api}")(who) for api in ("drive", "gmail", "calendar", "people", "tasks")})
            for side, who in (("source", SRC_USER), ("target", TGT_USER)))
    for d in (o.drive, n.drive):      # a link holds an id of at least 20 characters
        d._new_id = lambda what, plain=d._new_id: "as-long-as-googles-" + plain(what)
    k = SimpleNamespace(auth=auth, db=db, settings=settings, o=o, n=n, go=run, new=lambda sid, kind="file": db.get_target_id(SRC_USER, sid, kind))
    k.box = o.drive.add_folder("Plans")
    k.plan, k.doc = o.drive.add_binary("plan.pdf", k.box, b"plan"), o.drive.add_native("Notes")
    o.drive.add_permission(k.plan, "user", "reader", email=CLIENT)
    k.mail = o.gmail.add_message(_mail(1), ["INBOX", "UNREAD"])
    k.meeting, k.contact = o.calendar.add_event("Kickoff"), o.people.add_contact("Asha", email="asha@x.com")
    k.list = o.tasks.add_list("My tasks"), o.tasks.add_list("Shopping")
    k.task = o.tasks.add_task(k.list[1], "Milk")

    def check():
        report = V.run(auth, db, settings, [SRC_USER], SERVICES, progress=lambda *_: None)
        V.save_user_results(db, report)
        k.per = report["users"][SRC_USER]
        k.why = {s: [*r["differences"], *r["missing"], *r["extras"], *r["notCopied"], *r["errors"],
                     *((c["key"], c["status"]) for c in r["checks"] if c.get("required", True) and c["status"] not in ("MATCHED", "EMPTY"))]
                 for s, r in k.per.items()}
        k.theirs = [s for s, r in k.per.items() for what in (r.get("theirs") or {}).values() for _ in what]
        return report["verdict"]
    k.check = check
    return k


def _first(k):
    k.go(delta=False)
    assert k.check() == "IDENTICAL" and not k.theirs, k.why


def _renamed(k, tid):
    k.n.drive.rename(tid, "theirs")
    k.n.drive.store[tid]["modifiedTime"] = LATER


def _deletes(k, tid):
    k.n.drive.files().delete(fileId=tid).execute()


ACTS = {
    "an email read": ("gmail", lambda k: k.n.gmail.relabel(k.new(k.mail, "message"), remove=("UNREAD",))),
    "an email archived": ("gmail", lambda k: k.n.gmail.relabel(k.new(k.mail, "message"), remove=("INBOX",))),
    "an email starred": ("gmail", lambda k: k.n.gmail.relabel(k.new(k.mail, "message"), add=("STARRED",))),
    "an email in the bin": ("gmail", lambda k: k.n.gmail.relabel(k.new(k.mail, "message"), add=("TRASH",), remove=("INBOX",))),
    "an email deleted": ("gmail", lambda k: k.n.gmail.remove_message(k.new(k.mail, "message"))),
    "a file renamed": ("drive", lambda k: _renamed(k, k.new(k.plan))),
    "a folder renamed": ("drive", lambda k: _renamed(k, k.new(k.box, "folder"))),
    "a file moved": ("drive", lambda k: k.n.drive.move(k.new(k.plan), k.n.drive.root_id)),
    "a file edited": ("drive", lambda k: k.n.drive.touch(k.new(k.plan), LATER, b"theirs", by=TGT_USER)),
    "a file shared": ("drive", lambda k: k.n.drive.add_permission(k.new(k.plan), "user", "writer", email="new@x.com")),
    "a share ended": ("drive", lambda k: k.n.drive.remove_permission(k.new(k.plan), CLIENT)),
    "a file in the bin": ("drive", lambda k: k.n.drive.trash(k.new(k.plan))),
    "a file deleted": ("drive", lambda k: _deletes(k, k.new(k.plan))),
    "a comment": ("drive", lambda k: k.n.drive.add_comment(k.new(k.doc), "theirs", "Alice")),
    "a meeting changed": ("calendar", lambda k: k.n.calendar.edit_event(k.new("primary::" + k.meeting, "event"), summary="theirs", updated=LATER)),
    "a meeting cancelled": ("calendar", lambda k: k.n.calendar.cancel_event(k.new("primary::" + k.meeting, "event"), updated=LATER)),
    "a contact changed": ("contacts", lambda k: k.n.people.edit_contact(k.new(k.contact, "contact"), "theirs", updated=LATER)),
    "a contact deleted": ("contacts", lambda k: k.n.people.remove_contact(k.new(k.contact, "contact"))),
    "a task done": ("tasks", lambda k: k.n.tasks.edit_task(k.new(k.list[1], "task_list"), k.new(k.task, "task"), updated=LATER, status="completed")),
    "a task deleted": ("tasks", lambda k: k.n.tasks.delete_task(k.new(k.list[1], "task_list"), k.new(k.task, "task"), updated=LATER)),
}


@pytest.mark.parametrize("used", [False, True])
@pytest.mark.parametrize("act", ACTS)
def test_what_they_change_themselves_is_set_apart(k, act, used):
    service, do = ACTS[act]
    _first(k)
    do(k)
    if used:
        _signs_in(k.auth)
    told = used or act == "a file edited"      # the copy's own versions tell who made an edit, signed in or not
    for _ in range(2):
        assert k.check() == ("IDENTICAL" if told else "DIFFERENCES"), k.why
        assert set(k.theirs) == ({service} if told else set())
        gate = parity_gate.assess(k.db.conn)
        assert bool(gate["theirs"]) is told and not (told and [d for d in gate["differences"] if d["service"] == service]), gate
        if not used:
            break
        k.go()      # a catch-up leaves it as it is, and it stays theirs
    if told:
        assert any("left as it is" in n for n in k.per[service]["notes"])
        assert "nobody" not in json.dumps(k.per[service]["notes"])


def test_what_is_theirs_is_kept_by_name_until_it_is_undone(k):
    _first(k)
    _signs_in(k.auth)
    _renamed(k, k.new(k.plan))
    k.check()
    rows = lambda: {(r["state"], r["item_id"]) for r in k.db.conn.execute(      # noqa: E731
        "SELECT * FROM verification_repair_queue WHERE resolution_reason=?", (account_in_use.THEIRS,))}
    assert rows() == {("RESOLVED", k.plan)}
    k.n.drive.store[k.new(k.plan)].update(name="plan.pdf", modifiedTime=k.o.drive.store[k.plan]["modifiedTime"])
    assert k.check() == "IDENTICAL" and not rows() and not k.theirs


@pytest.mark.parametrize("gone", ["in the bin", "for good"])
def test_who_deletes_the_only_copy_leaves_nothing_unread(k, gone):
    for fid in (k.plan, k.box):
        k.o.drive.store.pop(fid)
    k.o.drive.add_permission(k.doc, "user", "reader", email=CLIENT)
    k.o.drive.add_comment(k.doc, "what we said", "Alice")
    _first(k)
    _signs_in(k.auth)
    k.n.drive.trash(k.new(k.doc)) if gone == "in the bin" else _deletes(k, k.new(k.doc))
    assert k.check() == "IDENTICAL", k.why
    assert set(k.theirs) == {"drive"}


def test_what_changed_in_the_old_account_too_cannot_be_told(k):
    _first(k)
    _signs_in(k.auth)
    k.n.people.edit_contact(k.new(k.contact, "contact"), "theirs", updated=LATER)
    k.o.people.edit_contact(k.contact, "Asha Rai", updated="2098-01-01T00:00:00Z")
    assert k.check() == "DIFFERENCES" and not k.theirs


def test_their_own_new_things_are_not_counted(k):
    _first(k)
    k.n.drive.add_binary("own.pdf", data=b"own", mtime=LATER)
    k.n.gmail.add_message(_mail(9, "Fri, 02 Jan 2099 10:00:00 +0000"), ["INBOX"])
    assert k.check() == "DIFFERENCES"      # nobody works there yet: what is it, then?
    _signs_in(k.auth)
    assert k.check() == "IDENTICAL", k.why
    assert sum("of their own" in n for r in k.per.values() for n in r["notes"]) == 2


@pytest.mark.parametrize("above", [False, True])
def test_access_that_ended_in_the_old_account_is_never_called_theirs(k, monkeypatch, above):
    """Google does not say whether somebody ended it, so Bitport left it there: it stays named until it is gone."""
    with k.db.write() as conn:
        conn.execute("INSERT INTO colleague_map(source_email, target_email) VALUES ('bob@tenanta.com', ?)", (BOB,))
    fid = k.box if above else k.plan
    k.o.drive.add_permission(fid, "user", "reader", email="bob@tenanta.com")
    _first(k)
    _signs_in(k.auth)

    def unread(*a):
        raise TimeoutError("no answer")
    monkeypatch.setattr(people_left, "_still_there", unread)
    k.o.drive.remove_permission(fid, "bob@tenanta.com")
    k.o.drive.store[fid]["modifiedTime"] = "2098-01-01T00:00:00Z"
    k.go()
    for _ in range(2):
        assert k.check() == "DIFFERENCES" and not k.theirs
        assert any("extra grant" in str(d) and BOB in str(d) for d in k.why["drive"]), k.why
    k.n.drive.remove_permission(k.new(fid, "folder" if above else "file"), BOB)
    assert k.check() == "IDENTICAL", k.why


@pytest.mark.parametrize("where", ["a note", "a comment"])
def test_an_old_link_is_bitports_debt(k, where):
    """A text whose link opens the old file although that has a copy by now."""
    k.settings.rewrite_drive_links = True
    link = f"see https://drive.google.com/file/d/{k.plan}/view"
    if where == "a note":
        k.o.tasks.edit_task(k.list[1], k.task, updated="2026-01-01T00:00:00Z", notes=link)
    else:
        k.o.drive.add_comment(k.doc, link, "Alice")
    _first(k)
    _signs_in(k.auth)
    if where == "a note":
        k.n.tasks.edit_task(k.new(k.list[1], "task_list"), k.new(k.task, "task"), updated=LATER, notes=link)
    else:
        [thread] = k.n.drive.comment_store[k.new(k.doc)]
        assert k.new(k.plan) in thread["content"]
        thread["content"] = thread["content"].replace(k.new(k.plan), k.plan)
    assert k.check() == "DIFFERENCES" and not k.theirs


def test_many_deletions_at_once_look_like_an_accident(k):
    more = [k.o.people.add_contact(f"Contact {n}", email=f"c{n}@x.com") for n in range(14)]
    _first(k)
    _signs_in(k.auth)
    for rid in more[:3]:
        k.n.people.remove_contact(k.new(rid, "contact"))
    assert k.check() == "IDENTICAL" and len(k.theirs) == 3
    for rid in more[3:]:
        k.n.people.remove_contact(k.new(rid, "contact"))
    assert k.check() == "DIFFERENCES" and len(k.theirs) == 3, k.why


@pytest.mark.parametrize("who", ["they", "somebody in the old account"])
def test_a_deleted_list_leaves_the_rest_checked(k, who):
    """Until lesson 327 a list that somebody deleted in the old account kept the check of their tasks incomplete for good."""
    _first(k)
    _signs_in(k.auth)
    api, ls = (k.n.tasks, k.new(k.list[1], "task_list")) if who == "they" else (k.o.tasks, k.list[1])
    api.lists.pop(ls)
    api.task_store.pop(ls)
    assert k.check() == "IDENTICAL", k.why
    assert set(k.theirs) == ({"tasks"} if who == "they" else set())


def test_a_repair_that_is_asked_for_gets_what_is_theirs_too(k, monkeypatch):
    _first(k)
    _signs_in(k.auth)
    k.n.people.edit_contact(k.new(k.contact, "contact"), "theirs", updated=LATER)
    assert k.check() == "IDENTICAL"
    R.enable(k.db)
    got = []
    monkeypatch.setattr(R, "scoped_repair", lambda a, d, st, u, per, p: got.append(per["contacts"]["differences"]) or {})
    for asked in (False, True):
        R.finished_user(k.auth, k.db, k.settings, SRC_USER, k.per, None, lambda f: f, lambda m: None, requested=asked)
    assert [[d["source"] for d in found] for found in got] == [[k.contact]]


def test_an_asked_for_repair_is_done_again_after_one_that_was_right(k):
    R.ensure(k.db)
    with k.db.write() as conn:
        conn.execute("INSERT INTO verification_repairs(source_user, fingerprint, state, started_at) VALUES (?,?,'VERIFIED','2026-01-01T00:00:00Z')",
                     (SRC_USER, "same"))
    assert not R._claim(k.db, SRC_USER, "same") and R._claim(k.db, SRC_USER, "same", requested=True)


def test_a_reset_forgets_what_the_last_check_went_by(k):
    _first(k)
    reset_service_ledger(k.db, SRC_USER, ["gmail"])
    assert [bool(k.db.event_stamp(SRC_USER, f"checked:{s}")) for s in ("gmail", "drive")] == [False, True]


def test_a_text_opens_an_old_file_only_where_that_has_a_copy():
    url = "https://drive.google.com/file/d/{}/view".format
    lookup = {"OLD_FILE_WITH_A_COPY_0001": "NEW_FILE_0000000000000001"}.get
    assert link_rewrite.opens_old(["", None, "see " + url("OLD_FILE_WITH_A_COPY_0001")], lookup)
    assert not link_rewrite.opens_old([url("NEW_FILE_0000000000000001"), url("OLD_FILE_WITHOUT_ONE_0001")], lookup)
