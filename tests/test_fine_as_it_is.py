"""What only a person can decide gets its right name, and their word holds (lesson 330). A file edited in both accounts read "Bitport
repairs it", while every catch-up left it as it was; and nobody could say that the new one is fine, so its owner stayed at "Needs a
look" for good."""
import json

import pytest

import known_issues
import native_fidelity
import parity_gate
import status_view
import verification_repairs as R
import verify_sample as V
from account_in_use import FINE, NO_WAY, TWICE
from tests.conftest import SRC_USER, TGT_USER
from tests.test_account_in_use import run  # noqa: F401
from tests.test_control_plane import ADMIN, cp  # noqa: F401
from tests.test_their_own_changes import ACTS, LATER, SERVICES, _first, k  # noqa: F401
from tests.test_ui_for_ssh_ops import _signed_in

KIND = "drive.edit_not_carried"


def _gate(k):
    return parity_gate.assess(k.db.conn, services=SERVICES)


def _left(k):
    return _gate(k)["differences"]


def _fine(k):
    R.leave_as_it_is(k.db, _left(k))


def _accepted(k):
    return sorted({a["item"] for a in _gate(k)["accepted"]})


def _in_both(k, when="2098-01-01T00:00:00.000Z", theirs=b"new text"):
    """The old file is edited, and its copy too; then a catch-up runs."""
    k.o.drive.touch(k.plan, when, b"old " + when.encode(), by=SRC_USER)
    k.n.drive.touch(k.new(k.plan), LATER, theirs, by=TGT_USER)
    k.go()


def test_a_file_edited_in_both_accounts_is_a_persons_to_decide(k):
    _first(k)
    _in_both(k)
    assert k.check() == "DIFFERENCES"
    [found] = _left(k)
    assert (found["kind"], found["how"], found["what"], found["fine"]) == (KIND, "person", "plan.pdf", True)
    assert json.loads(k.db.conn.execute("SELECT detail FROM verification_repair_queue WHERE finding_key=?",
                                        (found["key"],)).fetchone()[0])["diffs"][0] == TWICE
    [card] = status_view._check(_gate(k))["left"]
    assert card["who"] == "Needs you" and card["fine"] and card["what"] == ["plan.pdf"] and "It's fine as it is" in card["todo"]
    assert R.only_accepted(k.db.conn, SRC_USER)      # there is nothing a repair could do

    _fine(k)                                                             # the page is right at once ...
    gate = _gate(k)
    assert gate["verdict"] == "PARITY" and _accepted(k) == [k.plan] and gate["theirs"] == 0
    for theirs in (b"new text", b"and they go on writing"):              # ... and stays so
        k.n.drive.touch(k.new(k.plan), LATER, theirs, by=TGT_USER)
        k.go()
        assert k.check() == "IDENTICAL", k.why
        assert k.n.drive.content[k.new(k.plan)] == theirs and _accepted(k) == [k.plan] and not _left(k)

    k.o.drive.touch(k.plan, "2098-02-01T00:00:00.000Z", b"once more", by=SRC_USER)      # until the old one is edited again
    k.go()
    assert k.check() == "DIFFERENCES" and [d["kind"] for d in _left(k)] == [KIND]
    assert k.n.drive.content[k.new(k.plan)] == b"and they go on writing"


def test_until_the_next_catch_up_it_is_the_catch_ups(k):
    """Nobody has to choose yet: the copy is as Bitport wrote it."""
    _first(k)
    k.o.drive.touch(k.plan, LATER, b"newer", by=SRC_USER)
    assert k.check() == "DIFFERENCES" and [(d["kind"], d["how"]) for d in _left(k)] == [("drive.edited_on_source", "auto")]
    k.go()
    assert k.check() == "IDENTICAL"


def test_a_form_says_why_no_catch_up_can_bring_it(k, monkeypatch):
    monkeypatch.setattr(native_fidelity, "compare_form", lambda _old, _new, sid, tid: [] if (      # the stand-in has no Forms API
        k.o.drive.exports[sid] == k.n.drive.exports[tid]) else ["native Form structures differ"])
    k.auth._svcs |= {("source", "forms", SRC_USER): None, ("target", "forms", TGT_USER): None}
    form = k.o.drive.add_native("Signup", kind="form")
    _first(k)
    k.o.drive.edit_native(form, b"one question more", LATER)
    k.go()
    assert k.check() == "DIFFERENCES"
    [found] = _left(k)
    assert found["kind"] == KIND and found["what"] == "Signup" and NO_WAY in k.per["drive"]["differences"][0]["diffs"]
    _fine(k)
    for _ in range(2):
        assert _gate(k)["verdict"] == "PARITY"
        k.go()
        assert k.check() == "IDENTICAL", k.why


@pytest.mark.parametrize("act", [a for a in ACTS if a != "a file edited"])      # that one is theirs without a word
def test_every_difference_can_be_called_fine(k, act):
    service, do = ACTS[act]
    _first(k)
    do(k)                                                                # nobody has signed in, so it is a finding
    assert k.check() == "DIFFERENCES"
    items = {d["item"] for d in _left(k)}
    _fine(k)
    for _ in range(2):
        gate = _gate(k)
        assert gate["verdict"] == "PARITY" and {a["item"] for a in gate["accepted"]} == items, gate
        assert k.check() == "IDENTICAL", k.why
    assert {r["service"] for r in k.db.conn.execute("SELECT service FROM verification_repair_queue WHERE resolution_reason=?", (FINE,))} == {service}


def test_what_reads_right_again_is_accepted_no_more(k):
    _first(k)
    k.n.drive.rename(k.new(k.plan), "another name")
    k.check()
    _fine(k)
    k.check()
    assert _accepted(k) == [k.plan]
    k.n.drive.rename(k.new(k.plan), "plan.pdf")
    assert k.check() == "IDENTICAL" and not _accepted(k)
    k.n.drive.rename(k.new(k.plan), "another name")
    assert k.check() == "DIFFERENCES" and _left(k)                       # asked anew


def test_a_word_given_while_a_check_runs_is_not_lost(k):
    """The check has read the file already, and saves what it found once more at its end."""
    _first(k)
    _in_both(k)
    k.check()
    report = V.run(k.auth, k.db, k.settings, [SRC_USER], ("drive",), progress=lambda *_: None)
    _fine(k)
    V.save_user_results(k.db, report)
    gate = _gate(k)
    assert gate["verdict"] == "PARITY" and _accepted(k) == [k.plan], gate


def test_a_repair_somebody_orders_leaves_it_as_it_is(k, monkeypatch):
    _first(k)
    _in_both(k)
    k.check()
    _fine(k)
    k.check()
    worked = []
    monkeypatch.setattr(R, "scoped_repair", lambda auth, db, settings, user, per, progress=print: worked.append(per) or {})
    R.finished_user(k.auth, k.db, k.settings, SRC_USER, k.per, None, lambda f: f, lambda *_: None, requested=True)
    assert not any(r["differences"] or r["missing"] for per in worked for r in per.values())


def test_what_was_not_called_fine_still_shows(k):
    """One word is about one kind of thing: whatever else the last check named goes on being named."""
    _first(k)
    _in_both(k)
    k.n.drive.add_permission(k.new(k.box, "folder"), "user", "writer", email="new@x.com")
    k.check()
    by_kind = {d["kind"]: d for d in _left(k)}
    assert set(by_kind) == {KIND, "drive.grant_extra"}
    R.leave_as_it_is(k.db, [by_kind[KIND]])
    gate = _gate(k)
    assert gate["verdict"] == "NOT_PARITY" and {d["kind"] for d in gate["differences"]} == {"drive.grant_extra"}


def test_something_only_in_the_new_account_is_not_hidden_by_it(k):
    """Extras stand in no queue of findings: with the differences called fine, the saved check still names them."""
    _first(k)
    k.n.drive.rename(k.new(k.plan), "another name")
    k.check()
    with k.db.write() as conn:
        payload = json.loads(conn.execute("SELECT payload FROM user_verification WHERE service='drive'").fetchone()[0])
        conn.execute("UPDATE user_verification SET payload=? WHERE service='drive'", (json.dumps({**payload, "extras": [{"target": "x"}]}),))
    _fine(k)
    assert [d["kind"] for d in _left(k)] == ["drive.extras"]


def test_a_ledger_from_before_still_reads(k):
    _first(k)
    k.n.drive.rename(k.new(k.plan), "another name")
    k.check()
    kinds = [d["kind"] for d in _left(k)]
    with k.db.write() as conn:
        conn.execute("ALTER TABLE verification_repair_queue DROP COLUMN resolution_reason")
    assert [d["kind"] for d in _left(k)] == kinds and kinds


def test_what_to_do_names_the_button_only_where_it_is():
    for kind in known_issues.PLAIN:
        assert "It's fine as it is" not in known_issues.for_a_person(kind)[1]
        assert "It's fine as it is" in known_issues.for_a_person(kind, True)[1] and "leave it: " not in known_issues.for_a_person(kind, True)[1]


def test_the_page_says_it_and_only_what_was_shown(cp, k, monkeypatch, tmp_path):  # noqa: F811
    import api_server
    import domain_guard
    aid = _signed_in(cp, "boss@example.com", superadmin=True)
    monkeypatch.setattr(api_server, "_ledger_path", lambda _aid: str(k.db.path))
    monkeypatch.setattr(parity_gate, "HERE", tmp_path)

    def say(**body):
        return cp.post("/api/v2/parity-gate/fine", headers=ADMIN, json={"reason": "looked at it", "account_id": aid, "kind": KIND, "items": 1, **body}).json()
    _first(k)
    _in_both(k)
    k.check()
    for no in ({"items": 2}, {"kind": "drive.grant_extra"}):
        assert say(**no)["ok"] is False and [d["kind"] for d in _left(k)] == [KIND]
    monkeypatch.setattr(domain_guard, "finished", lambda *a, **kw: "approved")      # an approved migration stays as it was approved
    no = say()
    assert (no["ok"], no["detail"]) == (False, "approved") and _left(k)
    monkeypatch.setattr(domain_guard, "finished", lambda *a, **kw: "")
    assert say()["ok"] is True and not _left(k)
    page = json.loads((tmp_path / "logs" / "reports" / str(aid) / "parity-gate-latest.json").read_text())
    assert not page["differences"] and len(page["accepted"]) == 1          # what the page reads is renewed at once
