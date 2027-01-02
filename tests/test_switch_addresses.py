"""switch_addresses.py: on a domain switch every address on the domain reaches someone in the new Workspace (lesson 208).
No Google: Workspace is a directory that keeps Google's rules -- an address belongs to one person or group, only a domain of
this Workspace can be used, a domain goes only when nobody uses it, a renamed account keeps its former address."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httplib2
import pytest
from googleapiclient.errors import HttpError

import control_plane_db as cpdb
import cutover
import domain_guard
import domain_rename
import groups_engine
import lifecycle
import oauth_store
import switch_addresses as S
from db import MigrationDB
from tests.test_control_plane import cp  # noqa: F401 - the fixture
from tests.test_ui_for_ssh_ops import ADMIN, _signed_in

AID = 9508


def _refusal(status, text):
    return HttpError(httplib2.Response({"status": status}), ('{"error":{"message":"%s"}}' % text).encode())


class Workspace:
    def __init__(self, customer, domain, people, groups=()):
        self.customer, self.domains, self.taken, self.no_groups, self.given = customer, {domain}, set(), False, []
        self.all = {f"{customer}-{i}": {"what": what, "main": main, "aliases": list(extra)} for i, (what, (main, *extra)) in
                    enumerate([("users", p) for p in people] + [("groups", g) for g in groups])}
        self.off, self.archived = set(), set()

    def find(self, key):
        return next(((i, h) for i, h in self.all.items() if key in (i, h["main"], *h["aliases"])), (None, None))

    def users(self):
        return Calls(self, "users")

    def groups(self):
        if self.no_groups:
            raise _refusal(403, "Request had insufficient authentication scopes.")
        return Calls(self, "groups")

    def rename(self, address, to):
        """What a person does in Directory: the former address stays as an extra one."""
        _, h = self.find(address)
        h["aliases"] = [*h["aliases"], h["main"]]
        h["main"] = to
        h["aliases"] = [a for a in h["aliases"] if a != to]

    def remove_domain(self, domain):
        assert not [a for h in self.all.values() for a in (h["main"], *h["aliases"]) if a.endswith("@" + domain)]
        self.domains.remove(domain)

    def lookup(self, key):
        i, h = self.find(key)
        return h and {"id": i, "primaryEmail": h["main"], "customerId": self.customer}


class Calls:
    def __init__(self, ws, what, extra=False):
        self.ws, self.what, self.extra = ws, what, extra

    def aliases(self):
        return Calls(self.ws, self.what, True)

    def _call(self, fn):
        return SimpleNamespace(execute=lambda num_retries=0: fn())

    def list(self, customer, maxResults, pageToken=None):      # one a page: a second page must be read too
        rows = [{"id": i, "aliases": h["aliases"], "suspended": h["main"] in self.ws.off,
                 "archived": h["main"] in self.ws.archived,
                 "primaryEmail" if self.what == "users" else "email": h["main"]}
                for i, h in self.ws.all.items() if h["what"] == self.what]
        n = int(pageToken or 0)
        return self._call(lambda: {self.what: rows[n:n + 1], **({"nextPageToken": str(n + 1)} if n + 1 < len(rows) else {})})

    def _give(self, key, address):
        def go():
            if address.partition("@")[2] not in self.ws.domains:
                raise _refusal(404, "Domain not found.")
            if self.ws.find(address)[0] not in (None, key) or address in self.ws.taken:
                raise _refusal(409, "Entity already exists.")
            if self.extra:
                self.ws.all[key]["aliases"].append(address)
            else:
                self.ws.rename(key, address)
            self.ws.given.append(address)
            return {"id": key}
        return self._call(go)

    def patch(self, body, userKey=None, groupKey=None):
        return self._give(userKey or groupKey, body.get("primaryEmail") or body["email"])

    def insert(self, body, userKey=None, groupKey=None):
        return self._give(userKey or groupKey, body["alias"])

    def get(self, userKey=None, groupKey=None):
        def go():
            i, h = self.ws.find(userKey or groupKey)
            if not h or h["what"] != self.what:
                raise _refusal(404, "Resource Not Found: userKey")
            return {"id": i, "primaryEmail" if self.what == "users" else "email": h["main"]}
        return self._call(go)


class Auth:
    def __init__(self, old, new):
        self.old, self.new, self.asked = old, new, []

    def source_directory(self):
        return self.old

    def directory(self, tenant, writable=False, groups=False):
        assert tenant == "target"      # the old Workspace is only ever read
        self.asked.append((writable, groups))
        return self.new


@pytest.fixture
def day(tmp_path, monkeypatch):
    """boss@ (the admin) and rohan@, who also has sales@ and whose new account has another name; a group with a second
    address; temp@, whom nobody migrates; left@, suspended."""
    monkeypatch.setenv("CONTROL_PLANE_DB", str(tmp_path / "cp.db"))
    cpdb.apply_migrations(str(tmp_path / "cp.db"))
    monkeypatch.setattr(cutover, "HERE", tmp_path)
    monkeypatch.setattr(domain_rename.job_admission, "list_active", lambda: [])
    ledger, key = str(tmp_path / "migration.db"), tmp_path / "key.json"
    key.write_text("{}")
    d = MigrationDB(ledger)
    with d.write() as c:
        c.execute("INSERT INTO identity_map(source_email, target_email, entity_type) VALUES "
                  "('boss@x.example','boss@new.x.example','user'), ('rohan@x.example','rohan.b@new.x.example','user')")
    d.record_mapping(groups_engine.LEDGER_USER, "team@x.example", "team@new.x.example", "group")
    d.close()
    with cpdb.rw() as c:
        c.execute("INSERT INTO accounts (id,email,password_hash,name) VALUES(?,'s@example.test','f','s')", (AID,))
        for side, dom in (("source", "x.example"), ("target", "new.x.example")):
            c.execute("INSERT INTO tenant_configs (account_id,side,domain,admin_email,sa_key_path,db_path) VALUES(?,?,?,?,?,?)",
                      (AID, side, dom, f"boss@{dom}", str(key), ledger))
        c.execute("INSERT INTO run_events(at, account_id, job_name, event, pid, rc) VALUES "
                  "('2026-12-26T10:00:00.000Z',?,'migrate','finished',5,0)", (AID,))
    domain_guard.forget_renames()
    old = Workspace("C_OLD", "x.example", [("boss@x.example",), ("rohan@x.example", "sales@x.example"), ("temp@x.example",),
                                           ("left@x.example",)], [("team@x.example", "all@x.example")])
    old.off = {"left@x.example"}
    new = Workspace("C_NEW", "new.x.example", [("boss@new.x.example",), ("rohan.b@new.x.example",)], [("team@new.x.example",)])

    def lookup(key_path, subject, user_key):
        ws = next((w for w in (old, new) if w.find(subject)[0]), None)
        if ws is None:
            raise RuntimeError("invalid_grant: Invalid email or User ID")
        return ws.lookup(user_key)
    yield SimpleNamespace(old=old, new=new, auth=Auth(old, new), lookup=lookup, ledger=ledger)
    domain_guard.forget_renames()


def _item(key):
    return next((i for i in cutover.view(AID)["items"] if i["key"] == key), None)


def _old_side_lets_go(day):
    """The first half, as Google asks for it: another main domain, everyone renamed, extra addresses and the domain gone."""
    day.old.domains.add("old.x.example")
    for h in list(day.old.all.values()):
        day.old.rename(h["main"], h["main"].replace("@x.", "@old.x."))
        h["aliases"] = []
    day.old.remove_domain("x.example")


def test_a_whole_switch_leaves_no_address_without_someone(day):
    domain_rename.watch(AID, day.lookup)                               # an ordinary sweep: the admins' ids are kept
    assert _item("addresses")["detail"] == "Not checked yet."
    S.note(AID, auth=day.auth)
    it = _item("addresses")
    assert it["detail"].startswith("Used in the old Workspace by 3 people, 1 group and 2 extra addresses.")
    assert [(r["label"], r["status"]) for r in it["rows"]] == [("temp@x.example", "action")]      # not left@: suspended
    ask = _item("day")["action"]["ask"]
    assert "(all, boss, rohan, sales, team)" in ask and "temp" not in ask

    ok, said = S.give(AID, auth=day.auth)                              # clicked before the new Workspace has the domain
    assert not ok and "nothing was changed" in said and "Domain not found" in said and day.new.given == []

    _old_side_lets_go(day)
    domain_rename.watch(AID, day.lookup)
    assert domain_rename.auto_step(AID, lookup=day.lookup)["state"] == "applied"
    half = _item("switch")
    assert half["title"] == "The domain switch is half done" and "boss, rohan" in half["action"]["ask"]
    assert AID not in S.due(datetime.now(timezone.utc) + timedelta(days=2))       # the list is what was there before it

    day.new.domains.add("x.example")
    ok, said = S.give(AID, auth=day.auth)
    assert ok and said.startswith("6 addresses given on x.example.")
    assert day.new.given == ["rohan.b@x.example", "team@x.example", "all@x.example", "rohan@x.example", "sales@x.example",
                             "boss@x.example"]                         # the admin last: from then on Bitport sees the switch
    assert day.new.find("sales@x.example")[0] == day.new.find("rohan.b@x.example")[0]
    assert day.new.find("all@x.example")[0] == day.new.find("team@new.x.example")[0]

    domain_rename.watch(AID, day.lookup)
    assert domain_rename.auto_step(AID, lookup=day.lookup)["state"] == "applied"
    assert cutover.switch(AID)["appliedAt"]
    S.look(AID, auth=day.auth)
    it = _item("addresses")
    assert it["status"] == "action" and it["detail"] == "1 of 6 has nobody in the new Workspace yet." and "action" not in it
    assert "come back to the sender" in it["rows"][0]["detail"]        # temp@: a person's to decide, so no button
    day.new.find("boss@x.example")[1]["aliases"].append("temp@x.example")
    S.look(AID, auth=day.auth)
    assert (_item("addresses")["status"], _item("addresses")["detail"]) == ("ok", "All 6 reach someone in the new Workspace.")
    assert S.give(AID, auth=day.auth) == (True, "Everyone in this migration already has their address on x.example.")


def test_what_goes_from_the_old_workspace_on_the_day_is_not_forgotten(day):
    now = datetime(2027, 1, 5, 8, tzinfo=timezone.utc)
    S.note(AID, auth=day.auth, now=now)
    day.old.domains.add("old.x.example")
    day.old.rename("rohan@x.example", "rohan@old.x.example")           # the first steps, before Bitport can see a switch
    day.old.find("rohan@old.x.example")[1]["aliases"].remove("sales@x.example")
    S.note(AID, auth=day.auth, now=now + timedelta(hours=1))
    noted = S._load(AID)["addresses"]
    assert noted["sales@x.example"]["to"] == noted["rohan@x.example"]["to"] == "rohan.b@new.x.example"
    assert _item("addresses")["rows"][0]["label"] == "temp@x.example" and S._load(AID)["others"] == {}
    S.note(AID, auth=day.auth, now=now + timedelta(days=S.KEEP_DAYS + 1))
    assert "sales@x.example" not in S._load(AID)["addresses"]          # given up long ago: not brought back


def test_who_joins_the_old_workspace_later_is_said_the_same_day(day):
    """Lesson 222: named only on the list before a switch, which nobody opens for weeks."""
    def problems():
        with cpdb.ro() as c:
            return [tuple(r) for r in c.execute("SELECT status, occurrences, summary FROM incidents WHERE fingerprint LIKE '%:joined'")]
    S.note(AID, auth=day.auth)
    day.old.all["C_OLD-10"] = {"what": "groups", "main": "news@x.example", "aliases": []}
    S.note(AID, auth=day.auth)
    assert problems() == []                                            # temp@ was left out from the start, a group comes by itself
    assert {r["label"]: r["detail"][:7] for r in _item("addresses")["rows"]} == {"news@x.example": "a group", "temp@x.example": "not par"}
    day.old.all["C_OLD-9"] = {"what": "users", "main": "nina@x.example", "aliases": []}
    S.note(AID, auth=day.auth)
    S.note(AID, auth=day.auth)
    (status, times, said), = problems()
    assert (status, times) == ("open", 1) and "New there: nina@x.example." in said
    d = MigrationDB(day.ledger)
    with d.write() as c:
        c.execute("INSERT INTO identity_map(source_email, target_email, entity_type) VALUES ('nina@x.example','nina@new.x.example','user')")
    d.close()
    S.note(AID, auth=day.auth)
    assert [p[0] for p in problems()] == ["resolved"]


def test_an_address_someone_else_has_is_left_with_them_and_said(day, monkeypatch):
    stopped = []
    monkeypatch.setattr(domain_rename, "stop_jobs", lambda aid, why: stopped.append(aid) or 1)
    S.note(AID, auth=day.auth)
    assert not S.give(AID, auth=day.auth)[0] and stopped == []         # too early: a running catch-up goes on
    _old_side_lets_go(day)
    day.new.domains.add("x.example")
    day.new.taken = {"sales@x.example"}
    ok, said = S.give(AID, auth=day.auth)
    assert stopped == [AID] and "a last catch-up brings the rest" in said
    assert not ok and "5 addresses given" in said and "sales@x.example: someone else in the new Workspace has it already" in said
    day.new.given.clear()
    S.give(AID, auth=day.auth, budget=-1)
    assert day.new.given == []                                         # a click ends in time; the next does what is left
    day.new.taken = set()
    assert S.give(AID, auth=day.auth)[0] and day.new.given == ["sales@x.example"]


def test_groups_bitport_may_not_read_are_never_no_groups(day):
    day.old.no_groups = day.new.no_groups = True
    S.note(AID, auth=day.auth)
    it = _item("addresses")
    assert "groups not read" in it["detail"] and it["rows"][-1]["label"] == "Groups"
    day.old.no_groups = False
    S.note(AID, auth=day.auth)
    S.look(AID, auth=day.auth)
    assert "may not read groups" in next(r["why"] for r in S._load(AID)["left"] if r["address"] == "team@x.example")
    day.old.users = day.new.users = lambda: (_ for _ in ()).throw(RuntimeError("503 backend"))
    S.note(AID, auth=day.auth)
    S.look(AID, auth=day.auth)
    assert S._load(AID)["error"] == S._load(AID)["lookError"] == "503 backend" and len(S._load(AID)["addresses"]) == 6
    assert "could not be read" in S.give(AID, auth=day.auth)[1]


def test_without_an_administrator_the_list_has_what_bitport_knows_and_asks_for_the_rest(day, tmp_path):
    """Nobody can list the old Workspace's addresses there (lesson 283). The daily note failed, and the list stayed empty."""
    (tmp_path / "user-oauth-client.json").write_text("{}")             # beside the new side's key: each person signs in
    day.auth.source_directory = lambda: pytest.fail("there is nobody to ask")
    for who in ("rohan@x.example", "cat@x.example"):
        oauth_store.save_user(str(tmp_path / "user-tokens"), who, {"refresh_token": "r"})
    d = MigrationDB(day.ledger)
    with d.write() as c:
        c.execute("INSERT INTO colleague_map(source_email, target_email) VALUES ('dan@x.example','dan@new.x.example')")
    d.close()
    day.new.all["C_NEW-9"] = {"what": "users", "main": "dan@new.x.example", "aliases": []}
    S.note(AID, auth=day.auth)
    S.note(AID, auth=day.auth)
    it = _item("addresses")
    assert it["detail"].startswith("Bitport knows of 4 people and 1 group. On the day, one click gives the same addresses")
    assert [r["label"] for r in it["rows"]] == ["cat@x.example", "Any other address"]      # cat@ has no account there yet
    assert "Ask whoever runs it for the list" in it["rows"][1]["detail"]
    with cpdb.ro() as c:                                               # a late sign-in is the sign-in watch's to say
        assert not c.execute("SELECT 1 FROM incidents WHERE fingerprint LIKE '%:joined'").fetchone()
    with cpdb.rw() as c:
        for side, frm, to in (("source", "x.example", "old.x.example"), ("target", "new.x.example", "x.example")):
            c.execute("INSERT INTO domain_renames(account_id, side, from_domain, to_domain, admin_local, recorded_by, applied_at) "
                      "VALUES (?,?,?,?,'boss','domain watch','2027-01-04T10:00:00.000Z')", (AID, side, frm, to))
    day.new.domains.add("x.example")
    day.new.find("boss@new.x.example")[1]["aliases"].append("cat@x.example")
    assert S.give(AID, auth=day.auth)[0] and "dan@x.example" in day.new.given
    S.look(AID, auth=day.auth)
    it = _item("addresses")
    assert it["status"] == "ok" and it["detail"].startswith("All 5 reach someone in the new Workspace. Bitport knows of no others")


def test_the_old_workspace_is_read_once_a_day_until_approval(day):
    assert S.due() == [AID]
    S.note(AID, auth=day.auth)
    assert S.due() == [] and S.due(datetime.now(timezone.utc) + timedelta(hours=25)) == [AID]
    lifecycle.approve(AID, "boss")
    assert S.due(datetime.now(timezone.utc) + timedelta(hours=25)) == []
    ok, said = S.give(AID, auth=day.auth)
    assert not ok and "approved" in said and day.new.given == []


def test_no_second_group_beside_one_that_still_has_its_former_address(day, settings):
    """As for people (lesson 206): after the switch the groups pass looked for team@x, found team@new.x and made another."""
    with cpdb.rw() as c:
        for side, frm, to in (("source", "x.example", "old.x.example"), ("target", "new.x.example", "x.example")):
            c.execute("INSERT INTO domain_renames(account_id, side, from_domain, to_domain, admin_local, recorded_by, applied_at) "
                      "VALUES (?,?,?,?,'boss','domain watch','2027-01-05T09:00:00.000Z')", (AID, side, frm, to))
    domain_guard.forget_renames()
    settings.account_id, settings.source_domain, settings.target_domain = AID, "old.x.example", "x.example"
    settings.source_auth, settings.dry_run = "admin", False
    made, audit = [], []
    mig = groups_engine.GroupMigrator(SimpleNamespace(), SimpleNamespace(
        log_audit=lambda *a: audit.append(a), record_mapping=lambda *a: None, resolve_identity=lambda e: None), settings)
    mig.read_groups = lambda tenant: [{"email": "team@old.x.example" if tenant == "source" else "team@new.x.example"}]
    mig.read_members = lambda *a: []
    mig._write = lambda call: made.append(call) or {}
    mig.migrate()
    assert made == [] and mig.stats["failed"] == 1 and "still team@new.x.example" in audit[0][4]


def test_the_button_is_the_operators_and_is_logged(cp, monkeypatch):  # noqa: F811
    me = _signed_in(cp, "addresses-boss@example.com", superadmin=True)
    monkeypatch.setattr(S, "give", lambda aid: (True, f"3 addresses given for {aid}."))
    r = cp.post("/api/v2/cutover/addresses", json={"account_id": me, "reason": "the domain is there"}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["ok"] and r.json()["detail"] == f"3 addresses given for {me}."
    with cpdb.ro() as c:
        row = c.execute("SELECT * FROM operator_actions_log WHERE action='cutover.addresses' ORDER BY id DESC LIMIT 1").fetchone()
    assert dict(row)["outcome"] == "OK"
    assert cp.post("/api/v2/cutover/addresses", json={"account_id": me}, headers=ADMIN).status_code == 422
