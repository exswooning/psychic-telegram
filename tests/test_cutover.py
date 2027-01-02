"""The cutover checklist after a recorded domain switch (cutover.py, lesson 140): the final Delta, mail DNS, signatures
on the new addresses, apps to sign back into, approval. For designzgenius (17-21 Dec 2026) each was checked by hand,
and its client found the blank signature before anything in Bitport did."""
import asyncio
import json
import os
import re
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

import control_plane_db as cpdb
import cutover
import domain_rename
import lifecycle
import oauth_store
from db import MigrationDB
from tests.fakes import FakeAuth
from tests.test_client_issue_gaps import GOOD_KEY, _dns
from tests.test_control_plane import cp  # noqa: F401 - the fixture
from tests.test_ui_for_ssh_ops import _signed_in

APPLIED = "2026-12-17T15:40:00.000Z"
GOOD_DNS = {("x.example", "MX"): ["1 smtp.google.com."],
            ("x.example", "TXT"): ["v=spf1 include:_spf.google.com ~all"],
            ("google._domainkey.x.example", "TXT"): [f"v=DKIM1; k=rsa; p={GOOD_KEY}"],
            ("_dmarc.x.example", "TXT"): ["v=DMARC1; p=none"]}


@pytest.fixture(autouse=True)
def _reports(tmp_path, monkeypatch):
    monkeypatch.setattr(cutover, "HERE", tmp_path)


def _switch(aid, applied=APPLIED, db_path=None):
    with cpdb.rw() as c:
        c.execute("INSERT OR IGNORE INTO accounts (id,email,password_hash,name) VALUES(?,?,?,?)",
                  (aid, f"cutover-{aid}@example.test", "fixture", f"account {aid}"))
        for side, frm, to in (("source", "x.example", "old.x.example"), ("target", "new.x.example", "x.example")):
            c.execute("INSERT INTO domain_renames(account_id, side, from_domain, to_domain, admin_local, recorded_by, "
                      "recorded_at, applied_at) VALUES (?,?,?,?,?,?,?,?)",
                      (aid, side, frm, to, "admin", "boss", "2026-12-17T15:30:00.000Z", applied))
        for side, domain in (("source", "old.x.example"), ("target", "x.example")):      # every connected account has both
            c.execute("INSERT OR IGNORE INTO tenant_configs (account_id,side,domain,db_path) VALUES(?,?,?,?)",
                      (aid, side, domain, db_path))


def _run(aid, event, at, pid=5, rc=None):
    with cpdb.rw() as c:
        c.execute("INSERT INTO run_events(at, account_id, job_name, event, pid, rc) VALUES (?,?,?,?,?,?)",
                  (at, aid, "delta", event, pid, rc))


def _item(view, key):
    return next(i for i in view["items"] if i["key"] == key)


def test_nothing_shows_before_a_switch_and_a_recorded_one_waits_to_be_applied():
    assert cutover.view(9401)["switch"] is None
    _switch(9402, applied=None)
    v = cutover.view(9402)
    assert [(i["key"], i["status"]) for i in v["items"]] == [("switch", "waiting")]
    _switch(9403, applied=None)        # account 2: a rename the watch planned, then the migration was approved
    lifecycle.approve(9403, "boss")
    try:
        assert cutover.view(9403)["switch"] is None
    finally:
        lifecycle.undo(9403)


def test_the_final_delta_reads_owed_running_done_and_failed(tmp_path):
    ledger = str(tmp_path / "ledger.db")
    _switch(9404, db_path=ledger)
    owed = domain_rename._final_path(ledger, 9404)
    open(owed, "w").write("{}")
    assert _item(cutover.view(9404), "finalDelta")["status"] == "waiting"
    os.remove(owed)
    _run(9404, "started", "2026-12-17T15:00:00.000Z", pid=4)          # before the switch: not the final one
    _run(9404, "finished", "2026-12-17T15:20:00.000Z", pid=4, rc=0)
    assert "has not started" in _item(cutover.view(9404), "finalDelta")["detail"]
    _run(9404, "started", "2026-12-17T15:48:00.000Z")
    assert _item(cutover.view(9404), "finalDelta")["detail"] == "Running now."
    _run(9404, "finished", "2026-12-17T16:30:00.000Z", rc=0)
    f = _item(cutover.view(9404), "finalDelta")
    assert (f["status"], f["at"]) == ("ok", "2026-12-17T16:30:00.000Z")
    _switch(9405)
    _run(9405, "started", "2026-12-17T15:48:00.000Z")
    _run(9405, "finished", "2026-12-17T16:30:00.000Z", rc=2)
    assert _item(cutover.view(9405), "finalDelta")["status"] == "error"
    _run(9405, "started", "2026-12-17T17:00:00.000Z", pid=77)          # run again, as the page said (lesson 158)
    assert _item(cutover.view(9405), "finalDelta")["detail"] == "Running now."
    _run(9405, "finished", "2026-12-17T17:30:00.000Z", pid=77, rc=0)
    f = _item(cutover.view(9405), "finalDelta")
    assert (f["status"], f["at"]) == ("ok", "2026-12-17T17:30:00.000Z")
    # designzgenius's final Delta (17 Dec): "the process ended and no exit code was observed" -- not known, not failed
    _switch(9409)
    _run(9409, "started", "2026-12-17T15:48:56.472Z", pid=17408)
    with cpdb.rw() as c:
        c.execute("INSERT INTO run_events(at, account_id, job_name, event, pid, rc, detail) VALUES (?,?,?,?,?,?,?)",
                  ("2026-12-17T16:33:51.329Z", 9409, "delta", "finished", 17408, None,
                   "the process ended and no exit code was observed"))
    f = _item(cutover.view(9409), "finalDelta")
    assert f["status"] == "unknown" and "no exit code was observed" in f["detail"]


class _Auth(FakeAuth):
    def target_gmail(self, user):
        if user.startswith("e@"):
            raise RuntimeError("403 forbidden")
        return super().target_gmail(user)


def test_signatures_name_what_is_missing_and_where(settings):
    auth = _Auth(settings)
    pairs = [(f"{u}@old.x.example", f"{u}@x.example") for u in "abcde"]
    auth.target_gmail("a@x.example").set_signature("<b>A</b>")                 # carried
    auth.source_gmail("b@old.x.example").set_signature("<b>B</b>")             # not carried
    auth.target_gmail("d@x.example").add_send_as_alias("d@new.x.example", "<b>D</b>")   # left on the old address
    s = cutover.signatures(auth, pairs)
    got = {r["label"].split("@")[0]: r["status"] for r in s["rows"]}
    assert got == {"a": "ok", "b": "error", "c": "action", "d": "action", "e": "unknown"}
    rows = {r["label"].split("@")[0]: r["detail"] for r in s["rows"]}
    assert "only they can bring it over" in rows["c"] and "d@new.x.example" in rows["d"]
    assert s["status"] == "error" and s["detail"] == "1 set, 1 not there yet, 2 to ask about, 1 not read"


def _mail(gmail, mid, at, label="SENT"):
    got = gmail.add_message(f"Message-ID: <{mid}@x.example>\r\nSubject: hi\r\n\r\nhi".encode(), [label])
    gmail.messages[got]["internalDate"] = str(int(datetime.fromisoformat(at).timestamp() * 1000))


def test_who_still_sends_from_the_old_account_is_named_until_the_new_mailbox_has_it(settings):
    """designzgenius's info@ sent 4 emails from the old mailbox after its switch and nothing noticed (lesson 194)."""
    auth = _Auth(settings)                                                     # e@'s new mailbox cannot be read
    pairs = [(f"{u}@old.x.example", f"{u}@x.example") for u in "abcde"]
    first = "2026-12-22T09:00:00+00:00"
    for u in "abe":
        _mail(auth.source_gmail(f"{u}@old.x.example"), f"{u}1", first)
    _mail(auth.source_gmail("a@old.x.example"), "a2", "2026-12-27T09:00:00+00:00")
    _mail(auth.target_gmail("b@x.example"), "b1", first)                       # a catch-up has migrated it
    _mail(auth.source_gmail("c@old.x.example"), "c1", "2026-12-16T09:00:00+00:00")   # before the switch
    _mail(auth.source_gmail("d@old.x.example"), "d1", first, "INBOX")          # received, not sent
    s = cutover.old_accounts(auth, pairs, APPLIED)
    assert {r["label"][0]: r["status"] for r in s["rows"]} == {
        "a": "action", "b": "ok", "c": "ok", "d": "ok", "e": "unknown"}
    assert s["rows"][0] == {"label": "a@old.x.example", "status": "action", "detail":
                            "2 emails sent from the old account since the switch are only there, the last on 27 Dec."}
    assert s["status"] == "action" and s["detail"].startswith("1 of 5 people still sends from the old account.")
    days = int(re.search(r"last (\d+) days", s["detail"]).group(1))           # must reach back to the first of them
    assert timedelta(days=days) > datetime.now(timezone.utc) - datetime.fromisoformat(first)
    assert cutover.old_accounts(auth, pairs[1:4], APPLIED)["status"] == "ok"


def test_mail_dns_a_stop_is_an_error_and_a_missing_dmarc_something_to_do():
    assert cutover.dns("x.example", _dns(GOOD_DNS))["status"] == "ok"
    no_dmarc = cutover.dns("x.example", _dns({k: v for k, v in GOOD_DNS.items() if k[0] != "_dmarc.x.example"}))
    assert (no_dmarc["status"], no_dmarc["detail"]) == ("action", "To fix where the domain is managed: No DMARC record.")
    elsewhere = cutover.dns("x.example", _dns({**GOOD_DNS, ("x.example", "MX"): ["1 smtp.google.com.", "5 mx.old."]}))
    assert elsewhere["status"] == "error"


def _event(who, kind, app):
    return ({"actor": {"email": who}, "id": {"time": "2026-12-01T00:00:00Z"}}, {"name": kind}, {"app_name": app})


LOG = {"source": {"token": [_event("creative@x.example", "authorize", "Canva")],
                  "saml": [_event("creative@x.example", "login_success", "Slack")]},
       "target": {"token": [_event("creative@x.example", "authorize", "Canva")]}}


def _events(log):
    def side(name):
        if log.get(name) is None:
            raise RuntimeError("unauthorized_client")
        return lambda app: log[name].get(app, [])
    return side


def test_apps_name_who_has_not_signed_back_in():
    a = cutover.apps(_events(LOG))
    assert a["status"] == "action" and a["rows"] == [
        {"label": "creative", "status": "action", "detail": "Not signed back in yet: Slack"}]
    blind = cutover.apps(_events({"source": LOG["source"]}))            # no audit scope on the new Workspace
    assert blind["rows"][0]["detail"] == "Sign back in to Canva, Slack" and "Who has is not known" in blind["detail"]
    assert cutover.apps(_events({}))["status"] == "unknown"
    assert cutover.apps(_events({"source": {}, "target": {}}))["status"] == "ok"


def test_check_saves_what_it_read_and_the_sweep_checks_once_after_the_final_delta(settings):
    _switch(9406, db_path=settings.db_path)
    with closing(MigrationDB(settings.db_path)) as ledger:
        for u, kind in (("a", "user"), ("team", "group")):                # a group has no mailbox to read
            ledger.conn.execute("INSERT INTO identity_map (source_email,target_email,entity_type) VALUES(?,?,?)",
                                (f"{u}@old.x.example", f"{u}@x.example", kind))
        ledger.conn.commit()
    assert 9406 not in cutover.due()                                   # no final Delta has ended yet
    _run(9406, "started", "2026-12-17T15:48:00.000Z")
    _run(9406, "finished", "2026-12-17T16:30:00.000Z", rc=0)
    assert 9406 in cutover.due()
    auth = FakeAuth(settings)
    auth.target_gmail("a@x.example").set_signature("A")
    v = cutover.check(9406, settings=settings, auth=auth, events=_events(LOG), lookup=_dns(GOOD_DNS))
    assert {i["key"]: i["status"] for i in v["items"]} == {
        "finalDelta": "ok", "oldAccounts": "ok", "dns": "ok", "signatures": "ok", "apps": "action", "approval": "action"}
    assert v["checkedAt"] > "2026-12-17T16:30:00.000Z" and 9406 not in cutover.due()
    assert _item(cutover.view(9406), "signatures")["rows"] == [
        {"label": "a@x.example", "status": "ok", "detail": "Set on a@x.example"}]
    # info@'s first email from the old account came five days after the switch: one look is not enough (lesson 194).
    path = cutover._path(9406)
    path.write_text(json.dumps({**json.loads(path.read_text()), "checkedAt": (
        datetime.now(timezone.utc) - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%S.000Z")}))
    assert 9406 in cutover.due()
    lifecycle.approve(9406, "boss")
    try:
        assert 9406 not in cutover.due()
    finally:
        lifecycle.undo(9406)


def test_the_page_reads_and_rechecks_through_the_api(cp, monkeypatch):
    me = _signed_in(cp, "cutover-boss@example.com", superadmin=True)
    assert cp.get(f"/api/v2/cutover?account_id={me}").json()["switch"] is None
    _switch(me)
    v = cp.get(f"/api/v2/cutover?account_id={me}").json()
    assert [i["key"] for i in v["items"]] == ["finalDelta", "oldAccounts", "dns", "signatures", "apps", "approval"]
    assert _item(v, "dns")["detail"] == "Not checked yet."
    monkeypatch.setattr(cutover, "check", lambda aid: {"accountId": aid, "checked": True})
    assert cp.post(f"/api/v2/cutover/check?account_id={me}").json() == {"accountId": me, "checked": True}


def test_the_domain_rename_sweep_checks_each_due_account(monkeypatch):
    import api_server
    for name in ("watched_accounts", "accounts_pending", "final_runs_owed"):
        monkeypatch.setattr(domain_rename, name, lambda: [])
    monkeypatch.setattr(cutover, "due", lambda: [9407, 9408])
    seen = []

    def check(aid):
        seen.append(aid)
        if aid == 9407:
            raise RuntimeError("Google unreachable")
    monkeypatch.setattr(cutover, "check", check)
    asyncio.run(api_server._domain_rename_sweep())
    assert seen == [9407, 9408]                                        # one account's failure stops no other


def test_before_a_switch_the_list_prepares_it_and_writes_to_the_addresses_people_use(settings, tmp_path):
    """infinex, 27 Dec 2026: signatures, apps and DNS were read by hand before its switch (lesson 185)."""
    with cpdb.rw() as c:
        c.execute("INSERT OR IGNORE INTO accounts (id,email,password_hash,name) VALUES(9410,'b@example.test','f','b')")
        for side, domain in (("source", "x.example"), ("target", "new.x.example")):
            c.execute("INSERT INTO tenant_configs (account_id,side,domain,db_path) VALUES(9410,?,?,?)",
                      (side, domain, settings.db_path))
    with closing(MigrationDB(settings.db_path)) as ledger:
        for u in "ab":
            ledger.conn.execute("INSERT INTO identity_map (source_email,target_email,entity_type) VALUES(?,?,'user')",
                                (f"{u}@x.example", f"{u}@new.x.example"))
        ledger.conn.commit()
    auth = FakeAuth(settings)
    auth.target_gmail("a@new.x.example").set_signature("A")
    read = dict(settings=settings, auth=auth, events=_events(LOG), lookup=_dns(GOOD_DNS))
    assert "items" not in cutover.check(9410, **read)                  # nothing has migrated: no list, nothing read
    _run(9410, "finished", "2026-12-17T10:00:00.000Z", rc=0)
    v = cutover.view(9410)
    assert v["switch"] is None and v["checkedAt"] is None and "message" not in _item(v, "signatures")
    v = cutover.check(9410, **read)
    assert {i["key"]: i["status"] for i in v["items"]} == {"parity": "unknown", "addresses": "unknown", "groups": "unknown",
                                                           "passwords": "unknown", "signatures": "action", "apps": "action", "dns": "ok", "day": "waiting"}
    assert _item(v, "dns")["title"] == "Email settings of x.example today"   # the domain that changes over
    assert _item(v, "apps")["rows"] == [{"label": "creative", "status": "action", "detail": "Canva, Slack"}]
    m = _item(v, "signatures")["message"]
    assert m["to"] == ["b@x.example"] and "keep a copy" in m["text"]    # not a@, whose signature is there
    assert not cutover._path(9410).exists()                            # never read as the after-switch check
    # "Record the switch on this page" named a button that never existed: Bitport sees the change in Google itself.
    day = _item(v, "day")
    assert "remove x.example" in day["steps"][0] and any("notices the change" in x for x in day["steps"])
    said = " ".join([day["detail"], *day["steps"], *(i["title"] + i["detail"] for i in v["items"])])
    assert not any(w in said for w in ("record the switch", "lesson", "Delta", "API"))
    cutover._path(9410).with_name("parity-gate-latest.json").write_text(
        '{"verdict": "PARITY", "users": 2, "usersAtParity": 2, "asOf": "2026-12-27T12:32:22Z"}')
    assert _item(cutover.view(9410), "parity")["status"] == "ok"
    lifecycle.approve(9410, "boss")
    try:
        assert "items" not in cutover.view(9410)
    finally:
        lifecycle.undo(9410)


def test_the_list_names_who_never_opened_their_new_account():
    """An account that Bitport made has a password nobody knows: on the day of the switch nobody could have signed in (lesson 280)."""
    there = [{"primaryEmail": "A@new.x.example", "lastLoginTime": "1970-01-01T00:00:00.000Z"}, {"primaryEmail": "b@new.x.example",
             "lastLoginTime": "2026-12-30T05:00:00.000Z"}, {"primaryEmail": "c@new.x.example", "aliases": ["cat@new.x.example"]}]

    class Directory:
        def directory(self, tenant):
            assert tenant == "target"
            return self

        users = lambda self: self

        def list(self, pageToken=None, **_):
            at = int(pageToken or 0)
            page = {"users": there[at:at + 2], **({"nextPageToken": "2"} if len(there) > at + 2 else {})}
            return type("Ask", (), {"execute": lambda _, num_retries=0: page})()

    pairs = [(f"{u}@x.example", f"{u}@new.x.example") for u in ("a", "b", "cat", "gone")]
    it = cutover.first_passwords(Directory(), pairs)
    assert it["status"] == "action" and it["detail"].startswith("2 of 4 people have never opened their new account")
    assert [r["label"] for r in it["rows"]] == ["a@new.x.example", "cat@new.x.example"]      # an account that is gone: not this item's
    assert cutover.first_passwords(Directory(), pairs[1:2])["status"] == "ok"
    Directory.list = lambda self, **_: 1 / 0
    assert cutover.first_passwords(Directory(), pairs)["status"] == "unknown"      # not read is never "everybody"


def test_the_list_names_who_differs_in_a_group_and_asks_who_may_write_to_it(settings, db, monkeypatch):
    """Lesson 224: who left a group in the old Workspace went on getting its emails in the new one, and nothing said so."""
    from db import bulk_seed_identities
    from groups_engine import GroupMigrator
    settings.source_domain, settings.target_domain = "x.example", "new.x.example"
    bulk_seed_identities(db, [("a@x.example", "a@new.x.example")])
    there = {"source": {"sales@x.example": ["a@x.example", "far@else.org"], "team@x.example": ["a@x.example"]},
             "target": {"sales@new.x.example": ["a@new.x.example", "left@new.x.example"], "team@new.x.example": ["a@new.x.example"]}}
    monkeypatch.setattr(GroupMigrator, "read_groups", lambda self, side: [{"email": g} for g in there[side]])
    monkeypatch.setattr(GroupMigrator, "read_members", lambda self, side, g: [{"email": m} for m in there[side][g]])
    it = cutover.groups(None, db, settings)
    assert it["status"] == "action" and it["detail"].startswith("1 of 2 differs from the old Workspace.")
    assert "people outside may write to it" in it["detail"]
    assert it["rows"] == [{"label": "sales@x.example", "status": "action", "detail": (
        "not migrated, to add by hand: far@else.org; only in the new one: left@new.x.example.")}]
    there["source"].pop("sales@x.example")
    assert cutover.groups(None, db, settings)["detail"].startswith("The one group is in the new Workspace with the same people.")
    there["source"].clear()
    assert cutover.groups(None, db, settings) is None                  # no groups: nothing to say
    # Without an administrator Google leaves out a group that nobody who signed in may look into, and says nothing (lesson 308).
    settings.source_auth = "user"
    unseen = cutover.groups(None, db, settings)
    assert unseen["status"] == "unknown" and "Compare with the client's own list of groups" in unseen["detail"]
    there["source"]["team@x.example"] = ["a@x.example"]
    seen = cutover.groups(None, db, settings)
    assert seen["status"] == "action" and seen["detail"].endswith("one that is not in the new Workspace come back.")
    monkeypatch.setattr(GroupMigrator, "read_groups", lambda self, side: 1 / 0)
    assert cutover.groups(None, db, settings)["status"] == "unknown"


def test_the_list_says_which_sites_go_with_the_domain(db):
    """Lesson 286: Google deletes every site built on a domain when that domain is removed, and the list said to remove it."""
    from config import no_copy
    from drive_engine import _named
    assert cutover.by_hand(db, "x.example") is None
    site, earth, sheet = (f"application/vnd.google-apps.{k}" for k in ("site", "earth", "fusiontable"))
    for who, fid, mime in (("a@x.example", "1", earth), ("a@x.example", "2", earth), ("b@x.example", "3", sheet)):
        status, why = no_copy(mime)
        db.log_audit(who, fid, "file", status, _named({"name": "Our plan"}, why))
    it = cutover.by_hand(db, "x.example")
    assert [(r["label"], r["detail"][:27]) for r in it["rows"]] == [("a@x.example (2)", "A Google Earth project. Its")]
    assert it["status"] == "action" and "Sites come first" not in it["detail"]
    db.log_audit("b@x.example", "4", "file", no_copy(site)[0], _named({"name": "Intranet"}, no_copy(site)[1]))
    it = cutover.by_hand(db, "x.example")
    assert it["detail"].endswith("Google deletes them for good as soon as x.example is removed from the old Workspace.")
    assert it["rows"][1]["label"] == "b@x.example" and "Duplicate site" in it["rows"][1]["detail"]


def test_half_way_through_a_switch_the_list_says_what_is_left_and_who_has_no_new_address():
    """The old Workspace gives the domain up first; Google may take days before the new one can have it (lesson 206).
    Until then the page showed the list for after a switch: another domain's email settings, and an approval."""
    with cpdb.rw() as c:
        c.execute("INSERT OR IGNORE INTO accounts (id,email,password_hash,name) VALUES(9412,'h@example.test','f','h')")
        for side, domain in (("source", "old.x.example"), ("target", "new.x.example")):
            c.execute("INSERT INTO tenant_configs (account_id,side,domain) VALUES(9412,?,?)", (side, domain))
        c.execute("INSERT INTO domain_renames(account_id, side, from_domain, to_domain, admin_local, recorded_by, applied_at) "
                  "VALUES (9412,'source','x.example','old.x.example','admin','domain watch',?)", (APPLIED,))
    assert cutover.switch(9412)["appliedAt"] is None and cutover.switch(9412)["waitsFor"] == "x.example"
    v = cutover.check(9412)                                            # nothing to read yet: no settings, no Google
    (half,) = v["items"]
    assert half["status"] == "action" and "old.x.example" in half["detail"] and "add x.example" in half["steps"][1]
    assert 9412 not in cutover.due()
    with cpdb.rw() as c:                                               # then the new one has it, but not everyone in it
        c.execute("INSERT INTO domain_renames(account_id, side, from_domain, to_domain, admin_local, recorded_by) "
                  "VALUES (9412,'target','new.x.example','x.example','admin','domain watch')")
        c.execute("INSERT INTO incidents(account_id, job_name, kind, severity, fingerprint, title, summary) VALUES "
                  "(9412,'domain-rename','domain_rename','warn','domain-rename:9412:people','t','In the new Workspace: b@')")
    v = cutover.view(9412)
    assert [(i["key"], i["status"]) for i in v["items"]] == [("people", "action"), ("switch", "waiting")]
    assert v["items"][0]["detail"] == "In the new Workspace: b@"


def test_after_the_switch_the_message_asks_to_add_the_signature_again():
    _switch(9411)
    cutover._path(9411).parent.mkdir(parents=True, exist_ok=True)
    cutover._path(9411).write_text('{"oldAccounts": {"status": "action", "detail": "", "rows": ['
                                   '{"label": "d@old.x.example", "status": "action", "detail": "1 email"}]},'
                                   ' "signatures": {"status": "error", "detail": "", "rows": ['
                                   '{"label": "a@x.example", "status": "ok", "detail": ""},'
                                   '{"label": "b@x.example", "status": "error", "detail": "a Delta carries it"},'
                                   '{"label": "c@x.example", "status": "action", "detail": "ask"}]}}')
    m = _item(cutover.view(9411), "signatures")["message"]
    assert m["to"] == ["c@x.example"] and "add it again" in m["text"]   # b@'s is Bitport's to carry, not theirs
    m = _item(cutover.view(9411), "oldAccounts")["message"]
    assert m["to"] == ["d@old.x.example"] and "Remove the old account" in m["text"]
    assert "we will migrate those emails" in m["text"]


# -- without an administrator in the old Workspace (lesson 283) ------------------------------------------------------------
@pytest.fixture
def alone(tmp_path):
    """A migration after its switch where each person signed in for themselves, and nobody's sign-in works any more."""
    (tmp_path / "key.json").write_text("{}")
    (tmp_path / "user-oauth-client.json").write_text("{}")
    _switch(9414, db_path=str(tmp_path / "ledger.db"))
    with cpdb.rw() as c:
        c.execute("UPDATE tenant_configs SET sa_key_path=? WHERE account_id=9414 AND side='target'", (str(tmp_path / "key.json"),))
    oauth_store.save_user(str(tmp_path / "user-tokens"), "ann@old.x.example", {"refresh_token": "r"})
    oauth_store.set_aside(str(tmp_path / "user-tokens"), "ann@old.x.example", True)
    return str(tmp_path / "user-tokens")


def test_the_last_catch_up_where_nobody_can_be_read_any_more(alone):
    """The old accounts were closed to free the domain: there is no last catch-up, and the page said to start one."""
    run = lambda event, at, **kw: _run(9414, event, at, **kw)      # noqa: E731
    run("started", "2026-12-17T14:45:00.000Z", pid=4)
    run("finished", "2026-12-17T14:47:00.000Z", pid=4, rc=0)
    v = cutover.view(9414)
    f = _item(v, "finalDelta")
    assert (f["status"], f["at"]) == ("unknown", "2026-12-17T14:45:00.000Z")          # up to when everything was fetched
    assert "so there is none" in f["detail"] and "sign-in link again" in f["detail"]
    assert v["switch"]["sides"]["source"]["to"] == "no longer open to Bitport" and "oldAccounts" not in [i["key"] for i in v["items"]]
    assert 9414 in cutover.due()                                                      # the rest of the list is still read
    oauth_store.set_aside(alone, "ann@old.x.example", False)                          # Ann opened her link again
    v = cutover.view(9414)
    assert v["switch"]["sides"]["source"]["to"] == "old.x.example" and "oldAccounts" in [i["key"] for i in v["items"]]
    assert _item(v, "finalDelta")["detail"].startswith("It has not started.")
    run("started", "2026-12-17T16:00:00.000Z", pid=6)
    run("finished", "2026-12-17T16:02:00.000Z", pid=6, rc=0)
    oauth_store.set_aside(alone, "ann@old.x.example", True)
    assert _item(cutover.view(9414), "finalDelta")["status"] == "ok"                  # closed after it: nothing is missing


def test_who_is_asked_for_what_without_an_administrator():
    do, ask = (" ".join(cutover._let_go("x.example", a)) for a in (False, True))
    assert do.startswith("In the old Workspace, sign in to admin.google.com as the admin.") and do.endswith("and remove x.example.")
    assert "as the admin" not in ask and ask.count("x.example") >= 3
    for what in ("Ask whoever runs the old Workspace", "two more weeks", "close the old Workspace instead",
                 "https://toolbox.googleapps.com/apps/recovery/domain_in_use"):
        assert what in ask
    before, after = (cutover.own_apps(["ann@x.example"], switched) for switched in (False, True))
    assert before["status"] == "action" and "myaccount.google.com/linkedapps" in before["message"]["text"]
    assert after["status"] == "unknown" and "try each of them once" in after["message"]["text"]
    assert before["message"]["to"] == after["message"]["to"] == ["ann@x.example"]


def test_a_side_that_was_renamed_twice_reads_from_its_first_name_to_its_last():
    _switch(9415)
    with cpdb.rw() as c:
        c.execute("INSERT INTO domain_renames(account_id, side, from_domain, to_domain, admin_local, recorded_by, applied_at) "
                  "VALUES (9415,'source','old.x.example','moved.example','-','domain watch',?)", (APPLIED,))
    assert cutover.switch(9415)["sides"]["source"] == {"from": "x.example", "to": "moved.example"}


def test_a_deleted_accounts_switch_stops_nobody_elses_list():
    _switch(9418)
    with cpdb.rw() as c:
        c.execute("DELETE FROM tenant_configs WHERE account_id=9418")
    cutover.due()
    assert _item(cutover.view(9418), "finalDelta")["status"] == "error"


def test_everything_matches_names_what_is_still_open():
    """ "2 of 3 people match" said nothing of the shared drive that was the reason: it is nobody's own."""
    path = cutover._path(9416).with_name("parity-gate-latest.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"verdict": "NOT AT PARITY", "users": 3, "usersAtParity": 3, "asOf": "2026-12-27T12:32:22Z",
                                "differences": [{"kind": "shared_drive_copies", "name": "Sales", "how": "person"}]}))
    it = cutover._parity(9416)
    assert it["status"] == "action" and "Still open: " in it["detail"] and it["detail"].endswith("Finish the rest before the switch.")


def test_the_last_catch_up_of_a_small_workspace_was_over_before_anybody_looked():
    """Lesson 285: the observer looks every 30 seconds. Over by then, the run had no start on record, and the page said for good
    that it had not started."""
    import run_watch
    _switch(9417)
    run_watch.record_finished(9417, "delta", 0, 41, "2026-12-17T15:48:00.000Z", argv=["main.py", "delta", "--account-id", "9417"])
    assert _item(cutover.view(9417), "finalDelta")["status"] == "ok"


def test_who_has_not_signed_in_is_on_the_list_before_the_switch(monkeypatch):
    """Without an administrator only who signs in is migrated, and info@ is forgotten first (lesson 287)."""
    import user_signin
    one = lambda who, **kw: {"user": who, "signedIn": True, "again": False, "since": "x", "status": "DONE", **kw}      # noqa: E731

    def item(known, *people):
        monkeypatch.setattr(user_signin, "everybody", lambda st, fresh: (list(people), known))
        return cutover.not_signed_in(None)
    everybody = item(True, one("ann"), one("ben"))
    assert (everybody["status"], everybody["rows"]) == ("ok", []) and "switched off there do not show" in everybody["detail"]
    left = item(True, one("ann"), one("info", signedIn=False, status=None), one("cat", signedIn=False, again=True), one("dan", status=None))
    assert left["status"] == "action" and "Google does not show" not in left["detail"]
    assert {r["label"]: r["detail"].split(",")[0] for r in left["rows"]} == {
        "info": "Has an account in the old Workspace and never signed in.", "cat": "Google no longer accepts their sign-in", "dan": "Signed in"}
    unknown = item(False, one("ann"))
    assert unknown["status"] == "unknown" and "mailboxes such as info@" in unknown["detail"] and unknown["rows"] == []
