"""Random work on both sides of a migrated Drive, judged after every catch-up (lessons 229 to 232): what the old side changed
arrives, and what people did in the new Workspace holds. Twelve thousand of these histories found most of what
test_catch_up_both_sides names. HISTORIES=500 plays more than the suite does, HISTORY=17 that one alone; a failure prints
who did what."""
import os
import random
from datetime import datetime, timedelta, timezone

import pytest

import account_in_use
import drive_engine
from db import bulk_seed_identities
from resilience import DailyQuotaGuard
from tests.conftest import SRC_USER, TGT_USER
from tests.fakes import FOLDER_MIME

BOB, BOB_NEW, CLIENT, CAROL = "bob@tenanta.com", "bob@tenantb.com", "client@partner.com", "carol@tenantb.com"
LOOKS = {"starred": False, "description": "", "folderColorRgb": None, "copyRequiresWriterPermission": False, "writersCanShare": True}
SEEDS = [int(os.environ["HISTORY"])] if os.getenv("HISTORY") else range(int(os.getenv("HISTORIES", "16")))
TIME = "%Y-%m-%dT%H:%M:%SZ"
FIRST = "new_file new_file new_file new_doc new_doc new_doc new_shortcut new_folder share comment look new_form".split()
OLD_WORK = ("new_folder new_file new_doc new_shortcut new_form edit edit edit rename move share unshare change_role end_date "
            "comment reply edit_comment look look lock unlock bin unbin").split()
OWNERS_WORK = "edit edit edit edit rename move share unshare change_role look comment reply edit_comment drop_comment bin delete new_file lock".split()
COLLEAGUES_WORK = "edit edit edit edit comment reply unrecorded".split()


def kind(m):
    return {FOLDER_MIME: "folder", "application/vnd.google-apps.shortcut": "shortcut", "application/vnd.google-apps.form": "form"}.get(
        m["mimeType"], "doc" if "google-apps" in m["mimeType"] else "binary")


def seen(svc, fid, copies=None, dates=True):
    """What a person sees of an item, as {aspect: value}. `copies` (old id -> copy) puts the old side in the new one's terms."""
    m, there = svc.store[fid], lambda i: (copies or {}).get(i, i)
    out = {"name": m["name"], "time": m["modifiedTime"][:19], "folder": there((m.get("parents") or [None])[0]),
           "content": svc.content.get(fid) or svc.exports.get(fid) or None, "points at": there((m.get("shortcutDetails") or {}).get("targetId")),
           "locked": any(r.get("readOnly") for r in m.get("contentRestrictions") or []), "in the bin": bool(m.get("trashed")),
           **{k: m.get(k) if m.get(k) is not None else unset for k, unset in LOOKS.items()}}
    for p in svc.perms.get(fid, []):
        who = {BOB: BOB_NEW}.get(p.get("emailAddress"), p.get("emailAddress")) or p["type"]
        out[f"share:{who}"] = (p["role"], (p.get("expirationTime") or "")[:16] if dates else "")
    for c in svc.comment_store.get(fid, []):
        for x in (c, *c["replies"]):
            key = "says:" + x["content"].split("] ", 1)[-1]      # without the author and day Bitport puts in front
            out[key] = out.get(key, 0) + 1
    return out


class Side:
    """An account's Drive and a person at work in it. Every operation returns the item it touched."""

    def __init__(self, svc, rnd, now, word="", by=None):
        self.s, self.r, self.now, self.word, self.by, self.n, self.log = svc, rnd, now, word, by, 0, []

    def name(self, what):
        self.n += 1
        return f"{self.word}{what}{self.n}"

    def pick(self, *kinds, only=lambda m: True):
        found = [f["id"] for f in self.s.store.values() if f["id"] != self.s.root_id and not f.get("trashed")
                 and (not kinds or kind(f) in kinds) and only(f)]
        return self.r.choice(found) if found else None

    def below(self, fid):
        out, todo = {fid}, [fid]
        while todo:
            up = todo.pop()
            todo += [f["id"] for f in self.s.store.values() if up in f["parents"] and f["id"] not in out]
            out |= set(todo)
        return out

    def place(self, beside=()):
        return self.pick("folder", only=lambda m: m["id"] not in beside) if self.r.random() < .8 else None

    def put(self, fid, touch=True, **fields):
        self.s.store[fid].update(fields)
        self.s._mark(fid)
        if touch:
            self.s.store[fid]["modifiedTime"] = self.now()
        return fid

    def open(self, m):
        return not any(r.get("readOnly") for r in m.get("contentRestrictions") or [])

    def new_folder(self):
        return self.s.add_folder(self.name("dir"), self.place() or self.s.root_id, mtime=self.now())

    def new_file(self):
        return self.s.add_binary(self.name("f") + ".pdf", self.place() or self.s.root_id, data=self.name("data").encode(), mtime=self.now())

    def new_doc(self, which=("document", "spreadsheet", "presentation")):
        return self.s.add_native(self.name("doc"), self.place() or self.s.root_id, kind=self.r.choice(which),
                                 export_bytes=self.name("text").encode(), mtime=self.now())

    def new_form(self):
        return self.new_doc(("form",))

    def new_shortcut(self):
        if to := self.pick("folder", "doc", "form", "binary"):
            return self.put(self.s.add_shortcut(self.name("short"), to, self.place() or self.s.root_id))

    def edit(self):
        if fid := self.pick("doc", "doc", "form", "binary", only=self.open):
            if fid in self.s.exports:
                self.s.edit_native(fid, self.name("text").encode(), self.now(), by=self.by)
            else:
                self.s.touch(fid, self.now(), data=self.name("data").encode(), by=self.by)
            return fid

    def rename(self):
        if fid := self.pick(only=self.open):
            self.s.rename(fid, self.name("name"))
            return self.put(fid)

    def move(self):
        if fid := self.pick():
            self.s.move(fid, self.place(beside=self.below(fid)) or self.s.root_id)
            return self.put(fid)

    def look(self):
        if fid := self.pick():
            of = kind(self.s.store[fid])
            what = self.r.choice([k for k in LOOKS if k in ("starred", "description") or of != "shortcut" and (k != "folderColorRgb" or of == "folder")])
            new = {"description": self.name("about"), "folderColorRgb": self.r.choice(["#ac725e", "#d06b64"])}
            return self.put(fid, what == "description", **{what: new.get(what, not self.s.store[fid].get(what, LOOKS[what]))})

    def lock(self):
        if fid := self.pick("doc", "form", "binary", only=self.open):
            return self.put(fid, contentRestrictions=[{"readOnly": True, "reason": self.name("final")}])

    def unlock(self):
        if fid := self.pick(only=lambda m: not self.open(m)):
            return self.put(fid, contentRestrictions=[{"readOnly": False}])

    def _share(self, fid=None):
        return self.r.choice(self.s.perms[fid]) if fid else self.pick("folder", "doc", "form", "binary", only=lambda m: self.s.perms.get(m["id"]))

    def share(self):
        fid, who = self.pick("folder", "doc", "form", "binary"), self.r.choice([BOB_NEW if self.word else BOB, CLIENT, CAROL if self.word else CLIENT, None])
        if fid and not any(p.get("emailAddress") == who for p in self.s.perms.get(fid, [])):
            p = self.s.add_permission(fid, "user" if who else "anyone", self.r.choice(["reader", "writer", "commenter"]), email=who)
            if who and not self.word and self.r.random() < .4:
                p["expirationTime"] = self._day()
            return self.put(fid)

    def _day(self):
        return (datetime.now(timezone.utc) + timedelta(days=self.r.randint(20, 300))).strftime(TIME)

    def end_date(self):
        if (fid := self._share()) and (p := self._share(fid))["type"] == "user":
            p.pop("expirationTime") if p.get("expirationTime") and self.r.random() < .5 else p.update(expirationTime=self._day())
            return self.put(fid)

    def unshare(self):
        if fid := self._share():
            self.s.perms[fid].remove(self._share(fid))
            return self.put(fid)

    def change_role(self):
        if fid := self._share():
            p = self._share(fid)
            p["role"] = self.r.choice([r for r in ("reader", "writer", "commenter") if r != p["role"]])
            return self.put(fid)

    def comment(self):
        if fid := self.pick("doc", "binary", only=self.open):
            self.s.comment_on(fid, self.name("says"), self.now())
            return fid

    def _said(self):
        return self.pick("doc", "binary", only=lambda m: self.open(m) and self.s.comment_store.get(m["id"]))

    def reply(self):
        if fid := self._said():
            self.r.choice(self.s.comment_store[fid])["replies"].append(
                {"id": self.s._new_id("rep"), "content": self.name("answers"), "author": {"displayName": "Someone"}})
            return self.put(fid)

    def edit_comment(self):
        if fid := self._said():
            self.r.choice([x for c in self.s.comment_store[fid] for x in (c, *c["replies"])])["content"] = self.name("says")
            return self.put(fid)

    def drop_comment(self):
        if fid := self._said():
            self.s.comment_store[fid].remove(self.r.choice(self.s.comment_store[fid]))
            return self.put(fid)

    def bin(self):
        if fid := self.pick():
            return [self.put(x, False, trashed=True) for x in sorted(self.below(fid))][0]

    def unbin(self):
        up = lambda m: self.s.store.get((m["parents"] or [None])[0]) or {"trashed": True}      # noqa: E731
        found = [f["id"] for f in self.s.store.values() if f.get("trashed") and not up(f).get("trashed")]
        if found:
            return [self.put(x, False, trashed=False) for x in sorted(self.below(self.r.choice(found)))][0]

    def delete(self):
        if fid := self.pick():
            self.s.files().delete(fileId=fid).execute()
            return fid

    def work(self, ops, times):
        for _ in range(times):
            op = self.r.choice(ops)
            self.log.append((op, getattr(self, op)()))


class New(Side):
    """The new account. `mine` holds what people did there, {(copy, aspect): value}, and `gone` {copy they deleted: old id}."""

    def __init__(self, *a, db, **kw):
        super().__init__(*a, **kw)
        self.db, self.mine, self.gone, self.own = db, {}, {}, set()

    def _of(self, copy):
        return next((r[0] for r in self.db.conn.execute("SELECT source_id FROM id_mapping WHERE target_id=?", (copy,))), None)

    def _gave(self, copy, who):
        row = self.db.conn.execute("SELECT error_message FROM audit_log WHERE item_type='acl' AND status='SUCCESS' AND item_id=?",
                                   (f"{self._of(copy)}:{who}",)).fetchone()
        return row and row[0][5:]

    def unrecorded(self):
        """A write of Bitport's own that no record names: in the owner's name, before they ever signed in."""
        if fid := self.pick("doc", only=lambda m: (m["id"], "content") not in self.mine):
            self.s._revisions[fid].append({"id": self.name("rev"), "modifiedTime": datetime.now(timezone.utc).strftime(TIME),
                                           "lastModifyingUser": {"me": True}})
            self.s._mark(fid)
            return fid

    def work(self, ops, times):
        for _ in range(times):
            was = {f: seen(self.s, f, dates=False) for f in self.s.store}
            super().work(ops, 1)
            for f in set(was) - set(self.s.store):
                self.gone[f] = self._of(f)
                self.mine = {k: v for k, v in self.mine.items() if k[0] != f}
            for f in self.s.store:
                now, before = seen(self.s, f, dates=False), was.get(f, {})
                self.own |= set() if before else {f}
                for what in {k for k in now.keys() | before.keys() if now.get(k) != before.get(k)}:
                    self.mine[(f, what)] = now.get(what)
                    if what.startswith("share:") and (now.get(what) or (None,))[0] == self._gave(f, what[6:]):
                        del self.mine[(f, what)]      # as Bitport gave it again: nobody could tell it from untouched

    def undone(self):
        """What they did and a catch-up took back."""
        out = []
        for (f, what), want in self.mine.items():
            have = seen(self.s, f, dates=False).get(what) if f in self.s.store else "the copy is gone"
            if what == "time" and ((f, "content") not in self.mine or kind(self.s.store.get(f) or {"mimeType": ""}) == "form"):
                continue      # a time of theirs is kept with an edit; a Form's edit cannot be told from the form editor's own
            if have != want:
                out.append(("taken back: " + what.split(":")[0], self._of(f), f, want, have))
        return out + [("made again", sid, f, None, None) for f, sid in self.gone.items() if sid and self._of(f) != sid]


def left_out(old, new, db, used):
    """What the old side has and the copy does not, unless it is people's own doing there or named for a person."""
    row = lambda t: {"folder": "folder", "shortcut": "shortcut"}.get(kind(t), "file")      # noqa: E731
    copies = {f["id"]: db.get_target_id(SRC_USER, f["id"], row(f)) for f in old.s.store.values()} | {old.s.root_id: new.s.root_id}
    theirs = lambda copy: (copy, "in the bin") in new.mine or copy in new.gone      # noqa: E731
    out = []
    for sid, copy in copies.items():
        m = old.s.store[sid]
        if sid == old.s.root_id or m.get("trashed") or theirs(copy):
            continue
        if copy not in new.s.store:
            to = old.s.store[m["shortcutDetails"]["targetId"]] if kind(m) == "shortcut" else {}
            if not (to.get("trashed") and not copies.get(to["id"])):      # it points at what was binned before it ever moved
                out.append(("missing", sid, copy, m["name"], None))
            continue
        named = lambda what, status: (db.get_audit(SRC_USER, sid, what) or {"status": 0})["status"] == status      # noqa: E731
        there, here = seen(old.s, sid, copies, dates=not used), seen(new.s, copy, dates=not used)
        for what in sorted(k for k in there.keys() | here.keys() if there.get(k) != here.get(k) and (copy, k) not in new.mine):
            if (what == "time" and any(f == copy for f, _ in new.mine)      # what they did moved it
                    or kind(m) == "form" and what in ("content", "time") and named("file_edited_twice", "KEPT_NEW_EDIT")
                    or what.startswith("says:") and (named("comment", "COMMENTS_HELD") or any(
                        f == copy and k.startswith("says:") and v is None for (f, k), v in new.mine.items()))
                    or used and (what in LOOKS or what == "locked" or what == "time" and kind(m) in ("folder", "shortcut"))
                    or what == "folder" and theirs(there[what])):
                continue
            out.append((what.split(":")[0], sid, copy, there.get(what), here.get(what)))
    for f in new.s.store.values():
        up, seen_ = f, set()
        while up["id"] != new.s.root_id and up["id"] not in seen_:
            seen_.add(up["id"])
            up = new.s.store.get((up.get("parents") or [new.s.root_id])[0], new.s.store[new.s.root_id])
        if up["id"] != new.s.root_id:
            out.append(("inside itself", None, f["id"], None, None))
        if f["id"] not in {*copies.values(), *new.own} and not f.get("trashed") and not f.get("driveId"):
            out.append(("a copy too many", None, f["id"], None, f["name"]))
    return out


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("who", ["nobody", "a colleague", "the owner"])
def test_history(who, seed, auth, db, settings, identity, monkeypatch):
    """`who` works in the copies between the catch-ups; "a colleague": while the copies' owner has not signed in yet."""
    bulk_seed_identities(db, [(BOB, BOB_NEW)])
    settings.transfer_mode, settings.rewrite_drive_links = ("server_side", "download_upload")[seed % 2], False
    monkeypatch.setattr(drive_engine, "MTIME_RECHECK_ROUNDS", 1)
    monkeypatch.setattr(drive_engine, "STAGING_SETTLE_SEC", 0)
    monkeypatch.setattr("resilience.RateLimiter.acquire", lambda self, *a, **k: None)
    rnd, ticks, used = random.Random(seed), iter(range(100_000)), who == "the owner"
    src, tgt = auth.source_drive(SRC_USER, writable=True), auth.target_drive(TGT_USER)
    old = Side(src, rnd, lambda: (datetime(2026, 12, 1) + timedelta(minutes=next(ticks))).strftime(TIME))
    new = New(tgt, rnd, lambda: (datetime.now(timezone.utc) + timedelta(hours=1, seconds=next(ticks))).strftime(TIME), "new-",
              BOB_NEW if who == "a colleague" else None, db=db)

    def catch_up(delta=True):
        assert used or not account_in_use.in_use(auth, db, SRC_USER, TGT_USER)      # as main asks before each
        quota = DailyQuotaGuard(db, TGT_USER, settings.effective_upload_cap())
        out = drive_engine.DriveMigrator(auth, db, settings, SRC_USER, TGT_USER, quota).run(delta=delta)
        wrong = left_out(old, new, db, used) + new.undone()
        if out.get("failed"):
            wrong += [("failed", None, None, None, r[0]) for r in db.conn.execute("SELECT error_message FROM audit_log WHERE status='FAILED'")]
        for what, sid, copy, want, have in wrong:
            did = lambda side, fid: [op for op, f in side.log if f == fid or op == "--"]      # noqa: E731
            print(f"{what} | old side: {did(old, sid)} | new: {did(new, copy)} | {want} -> {have}")
        assert not wrong, f"history {seed}, {who}: " + ", ".join(sorted({w[0] for w in wrong}))
        old.log.append(("--", None))
        new.log.append(("--", None))
    old.work(["new_folder"], 4)
    old.work(FIRST, 12)
    catch_up(False)
    settings.keep_deletions = used
    for _ in range(4):
        old.work(OLD_WORK, rnd.randint(1, 6))
        if who != "nobody":
            new.work(OWNERS_WORK if used else COLLEAGUES_WORK, rnd.randint(1, 4))
        catch_up()
