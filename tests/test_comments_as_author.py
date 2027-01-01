"""Each migrated comment is posted as its author's target account (domain-wide delegation); the owner posts it,
naming the author, only when Google refuses that (operator, 21 Nov 2026)."""
from types import SimpleNamespace

import pytest
from fakes import FakePeople

import migration_comments as mc
import oauth_store
import user_signin


class _Exec(SimpleNamespace):
    def execute(self):
        return self.fn()


class _Refused(Exception):
    resp = SimpleNamespace(status=403)


class Drive:
    """One file's comments, shared by every account's client, each posting under its own name."""
    def __init__(self, store, who, perms=(), allowed=True):
        self.store, self.who, self.perms, self.allowed = store, who, list(perms), allowed

    def comments(self):
        drive = self

        class C:
            def list(self, **kw):
                return _Exec(fn=lambda: {"comments": [dict(c) for c in drive.store]})

            def create(self, fileId, body, **kw):
                def go():
                    if not drive.allowed:
                        raise _Refused()
                    c = {"id": f"c{len(drive.store)}", "content": body["content"], "author": {"displayName": drive.who},
                         "replies": [], **{k: body[k] for k in ("anchor",) if k in body}}
                    drive.store.append(c)
                    return {"id": c["id"]}
                return _Exec(fn=go)
        return C()

    def replies(self):
        drive = self

        class R:
            def create(self, fileId, commentId, body, **kw):
                def go():
                    if not drive.allowed:
                        raise _Refused()
                    c = next(c for c in drive.store if c["id"] == commentId)
                    c["replies"].append({"id": f"r{len(c['replies'])}", "content": body["content"],
                                         "action": body.get("action", ""), "author": {"displayName": drive.who}})
                    return {"id": c["replies"][-1]["id"]}
                return _Exec(fn=go)
        return R()

    def permissions(self):
        drive = self
        return SimpleNamespace(list=lambda **kw: _Exec(fn=lambda: {"permissions": drive.perms}))


def _migrator(db, settings, source_comments, allowed=("carol@b.test",)):
    settings.source_domain = "a.test"
    db.conn.execute("INSERT OR REPLACE INTO identity_map (source_email, target_email) VALUES ('carol@a.test', 'carol@b.test')")
    db.record_mapping("dave@a.test", "S1", "T1", "file")
    src = Drive(source_comments, "src", perms=[{"id": "p-carol", "type": "user", "emailAddress": "carol@a.test"},
                                               {"id": "p-out", "type": "user", "emailAddress": "x@elsewhere.test"}])
    shared = []
    tgt = Drive(shared, "Dave B")
    people = [{"primaryEmail": "carol@a.test", "name": {"fullName": "Carol"}},
              {"primaryEmail": "ram1@a.test", "name": {"fullName": "Ram Sharma"}},
              {"primaryEmail": "ram2@a.test", "name": {"fullName": "Ram Sharma"}}]
    directory = SimpleNamespace(users=lambda: SimpleNamespace(list=lambda **kw: _Exec(fn=lambda: {"users": people})))
    mc._NAMES.clear()
    auth = SimpleNamespace(target_drive=lambda who: Drive(shared, who, allowed=who in allowed),
                           source_directory=lambda: directory)
    return SimpleNamespace(settings=settings, db=db, src=src, tgt=tgt, auth=auth, source_user="dave@a.test",
                           target_user="dave@b.test", _retry=lambda fn, **kw: fn()), shared


def _comment(cid, text, author, when="2026-11-17T13:58:40Z", replies=()):
    return {"id": cid, "content": text, "createdTime": when, "author": author, "replies": list(replies)}


def test_a_colleagues_comment_is_posted_as_them(db, settings):
    src = [_comment("a", "Numbers in row 12 look off.", {"displayName": "Carol"},
                    replies=[{"id": "r", "content": "Fixed.", "createdTime": "2026-11-18T09:00:00Z", "action": "resolve",
                              "author": {"displayName": "Dave", "me": True}}])]
    m, target = _migrator(db, settings, src)
    mc.reconcile(m, "S1", "T1")
    (c,) = target
    assert c["author"]["displayName"] == "carol@b.test" and c["content"] == "Numbers in row 12 look off."
    assert c["replies"][0]["author"]["displayName"] == "Dave B" and c["replies"][0]["action"] == "resolve"
    assert mc.differences(src, target, lambda _: None) == []
    mc.reconcile(m, "S1", "T1")          # a second pass adopts what is there
    assert len(target) == 1 and len(target[0]["replies"]) == 1


def test_an_author_without_access_or_account_is_named_by_the_owner(db, settings):
    src = [_comment("a", "Who approved this?", {"displayName": "Carol"}),
           _comment("b", "From outside.", {"displayName": "X"})]
    m, target = _migrator(db, settings, src, allowed=())
    mc.reconcile(m, "S1", "T1")
    assert [c["author"]["displayName"] for c in target] == ["Dave B", "Dave B"]
    assert target[0]["content"] == "[Carol, 2026-11-17] Who approved this?"
    assert mc.differences(src, target, lambda _: None) == []


def test_two_people_of_one_name_are_never_guessed(db, settings):
    src = [_comment("a", "Hello.", {"displayName": "Ram Sharma"})]
    m, target = _migrator(db, settings, src, allowed=("ram1@b.test", "ram2@b.test"))
    mc.reconcile(m, "S1", "T1")
    assert target[0]["author"]["displayName"] == "Dave B" and target[0]["content"].startswith("[Ram Sharma, ")


def test_switched_off_it_posts_as_the_owner(db, settings):
    settings.comments_as_author = False
    src = [_comment("a", "Hi.", {"displayName": "Carol"})]
    m, target = _migrator(db, settings, src)
    mc.reconcile(m, "S1", "T1")
    assert target[0]["author"]["displayName"] == "Dave B" and target[0]["content"].startswith("[Carol, ")


def test_a_thread_left_failed_is_marked_fixed_when_a_later_pass_reconciles_it(db, settings):
    """fp2-live, 24 Nov 2026: t08's comment was reconciled and CONFIRMED while its row still read FAILED."""
    src = [_comment("a", "Please check.", {"displayName": "Carol"})]
    m, target = _migrator(db, settings, src)
    db.log_audit("dave@a.test", "S1", "comment", "FAILED", "failpoint drive.comment.created@1: reply lost")
    mc.reconcile(m, "S1", "T1")
    row = db.conn.execute("SELECT status FROM audit_log WHERE item_id='S1' AND item_type='comment'").fetchone()
    assert row[0] == "SUCCESS"
    assert db.conn.execute("SELECT new_status FROM item_retries WHERE item_id='S1'").fetchone()[0] == "SUCCESS"


@pytest.mark.parametrize("shown", [True, False])      # does the old Workspace show its directory to apps
def test_without_an_administrator_the_author_is_still_found(db, settings, tmp_path, shown):
    """Nobody can list the old Workspace as its administrator there, and every colleague's comment was posted by the file's owner
    (lesson 287). Whoever signed in sees the directory; where it is kept from apps, each sign-in says its own name."""
    src = [_comment("a", "Mine.", {"displayName": "Carol"}), _comment("b", "Ours.", {"displayName": "Ram Sharma"})]
    m, target = _migrator(db, settings, src, allowed=("carol@b.test", "ram1@b.test"))
    db.conn.execute("INSERT INTO identity_map (source_email, target_email) VALUES ('ram1@a.test', 'ram1@b.test')")
    settings.source_auth, settings.user_token_dir = "user", str(tmp_path)
    for who in ("carol", "dave", "gone", "ram1"):
        oauth_store.save_user(str(tmp_path), f"{who}@a.test", {"refresh_token": who, "scopes": [user_signin.DIRECTORY]})
    names = {"carol": "Carol", "dave": "Dave", "ram1": "Ram Sharma"}
    people = FakePeople("carol@a.test", "source")
    people.directory = {f"{n}@a.test": name for n, name in (names | {"ram2": "Ram Sharma"}).items()} if shown else {}

    def drive_of(who):
        said = lambda num_retries: {"user": {"displayName": names[who.split("@")[0]]}}      # noqa: E731 - "gone": an ended sign-in
        return SimpleNamespace(about=lambda: SimpleNamespace(get=lambda fields: SimpleNamespace(execute=said)))
    m.auth = SimpleNamespace(target_drive=m.auth.target_drive, source_people=lambda who: people, source_drive=drive_of)
    mc.reconcile(m, "S1", "T1")
    # With the whole directory there are two of that name, and it is not guessed which one wrote it.
    assert [(c["author"]["displayName"], c["content"]) for c in target] == [
        ("carol@b.test", "Mine."), ("Dave B", "[Ram Sharma, 2026-11-17] Ours.") if shown else ("ram1@b.test", "Ours.")]
