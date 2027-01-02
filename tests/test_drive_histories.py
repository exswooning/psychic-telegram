"""Random work on both sides of a migrated Drive, or of a shared drive, judged after every catch-up (lessons 229 to 232 and
248 to 254): what the old side changed arrives, and what people did in the new Workspace holds. Thousands of these histories
found most of what test_catch_up_both_sides and test_shared_drives_follow name. HISTORIES=500 plays more than the suite does,
HISTORY=17 that one alone, FOCUS="limit share" has those done more often; a failure prints who did what."""
import copy
import json
import os
import random
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import account_in_use
import drive_engine
import known_issues
import native_api
import repair
import shared_drives
import tenant_verify
import verification_repairs
import verify_sample
from db import bulk_seed_identities
from resilience import DailyQuotaGuard
from tests.conftest import SRC_USER, TGT_USER
from tests.fakes import FOLDER_MIME, LIMITED

BOB, BOB_NEW, CLIENT, CAROL = "bob@tenanta.com", "bob@tenantb.com", "client@partner.com", "carol@tenantb.com"
ALICE, ALICE_NEW = "alice@tenanta.com", "alice@tenantb.com"
LOOKS = {"starred": False, "description": "", "folderColorRgb": None, "copyRequiresWriterPermission": False, "editorsBanned": False,
         "writersCanShare": True}
SEEDS = [int(os.environ["HISTORY"])] if os.getenv("HISTORY") else range(int(os.getenv("HISTORIES", "16")))
TIME = "%Y-%m-%dT%H:%M:%SZ"
ROLES = ["reader", "commenter", "writer", "fileOrganizer", "organizer"]
FIRST = "new_file new_file new_file new_doc new_doc new_doc new_shortcut new_folder share comment look new_form limit".split()
OLD_WORK = ("new_folder new_file new_doc new_shortcut new_form edit edit edit rename move share unshare change_role end_date "
            "comment reply edit_comment look look lock unlock bin unbin limit shut").split()
OWNERS_WORK = "edit edit edit edit rename move share unshare change_role look comment reply edit_comment drop_comment bin delete new_file lock limit".split()
COLLEAGUES_WORK = "edit edit edit edit comment reply unrecorded".split()
IN_THE_DRIVE = "let_in let_in take_out re_role name_drive close_drive".split()
# What a person chose in the new Workspace: a repair leaves it. What took something from somebody, it puts back.
THEIRS = {"edit", "rename", "move", "share", "comment", "reply", "edit_comment", "drop_comment", "new_file", "let_in", "name_drive",
          "close_drive"}
CLOSES = ("driveMembersOnly", "domainUsersOnly")
for work in (OLD_WORK, OWNERS_WORK):
    work += [op for op in os.getenv("FOCUS", "").split() if op in work] * 8


def kind(m):
    return {FOLDER_MIME: "folder", "application/vnd.google-apps.shortcut": "shortcut", "application/vnd.google-apps.form": "form"}.get(
        m["mimeType"], "doc" if "google-apps" in m["mimeType"] else "binary")


def gives(svc, fid):
    """The folders whose people can open an item: up to the first that only chosen people may open, itself included."""
    out = [fid, *svc.above(fid)]
    shut = next((n for n, x in enumerate(out) if (svc.store.get(x) or {}).get(LIMITED)), len(out))
    return out[1:shut + 1]


def given(svc, x):
    """Whom a folder lets into what lies in it: those it was shared with, and whose it is."""
    whose = ((svc.store.get(x) or {}).get("owners") or [{}])[0].get("emailAddress")
    return svc.perms.get(x, []) + [{"type": "user", "emailAddress": whose, "role": "writer"}] * bool(whose and not svc.drive_of(x))


def seen(svc, fid, copies=None, dates=True, own=False):
    """What a person sees of an item, as {aspect: value}. `copies` (old id -> copy) puts the old side in the new one's terms.
    A share is who can open it, by its folders too; `own`: only whom it was shared with itself."""
    if fid in svc.shared_drives:
        out = {"name": svc.shared_drives[fid]["name"], **{k: v for k, v in (svc.shared_drives[fid].get("restrictions") or {}).items() if v}}
    else:
        m, there = svc.store[fid], lambda i: (copies or {}).get(i, i)
        up = (m.get("parents") or [None])[0]
        box = up in getattr(svc, "boxes", ())      # a closed folder Bitport made for a single file that Google had closed
        out = {"name": m["name"], "time": m["modifiedTime"][:19], "folder": there(svc.store[up]["parents"][0] if box else up),
               "content": svc.content.get(fid) or svc.exports.get(fid) or None, "points at": there((m.get("shortcutDetails") or {}).get("targetId")),
               "locked": any(r.get("readOnly") for r in m.get("contentRestrictions") or []), "in the bin": bool(m.get("trashed")),
               **{k: m.get(k) if m.get(k) is not None else unset for k, unset in LOOKS.items()
                  if not (svc.shared_drives and k in ("starred", "folderColorRgb", "writersCanShare"))}}      # two are each person's own there
        out |= {"limited": bool(m.get(LIMITED)), "closed": box} if kind(m) == "folder" else {"closed": box or bool(m.get(LIMITED))}
    for x in [fid, *(() if own else gives(svc, fid))]:
        for p in svc.perms.get(x, []) if x == fid else given(svc, x):
            who = {BOB: BOB_NEW, ALICE: ALICE_NEW}.get(p.get("emailAddress"), p.get("emailAddress")) or p["type"]
            if who in (SRC_USER, TGT_USER):
                continue      # in the new drive because Bitport made it, in the old one or not
            out.setdefault(f"share:{who}", set()).add((ROLES.index(p["role"]), (p.get("expirationTime") or "9")[:16] if dates else "9"))
    for what in [k for k in out if k.startswith("share:")]:      # the best one; what is left once that ends, Google does not say
        out[what] = [(ROLES[r], t) for r, t in [max(out[what])]]
    for c in svc.comment_store.get(fid, []):
        for x in (c, *c["replies"]):
            key = "says:" + x["content"].split("] ", 1)[-1]      # without the author and day Bitport puts in front
            out[key] = out.get(key, 0) + 1
    return out


class Side:
    """An account's Drive, or the shared drive `root`, and a person at work in it. Every operation returns the item it touched."""

    def __init__(self, svc, rnd, now, word="", by=None, root=None):
        self.s, self.r, self.now, self.word, self.by, self.n, self.log = svc, rnd, now, word, by, 0, []
        self.root, self.bobs = root or svc.root_id, []      # a colleague's folders, which this person puts things in

    def name(self, what):
        self.n += 1
        return f"{self.word}{what}{self.n}"

    def pick(self, *kinds, only=lambda m: True):
        found = [f["id"] for f in self.s.store.values() if f["id"] not in (self.s.root_id, *self.bobs) and not f.get("trashed")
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
        if self.bobs and self.r.random() < .25:
            return self.r.choice(self.bobs)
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
        return self.s.add_folder(self.name("dir"), self.place() or self.root, mtime=self.now())

    def new_file(self):
        return self.s.add_binary(self.name("f") + ".pdf", self.place() or self.root, data=self.name("data").encode(), mtime=self.now())

    def new_doc(self, which=("document", "spreadsheet", "presentation")):
        return self.s.add_native(self.name("doc"), self.place() or self.root, kind=self.r.choice(which),
                                 export_bytes=self.name("text").encode(), mtime=self.now())

    def new_form(self):
        return self.new_doc(("form",))

    def new_shortcut(self):
        if to := self.pick("folder", "doc", "form", "binary"):
            return self.put(self.s.add_shortcut(self.name("short"), to, self.place() or self.root))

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
            self.s.move(fid, self.place(beside=self.below(fid)) or self.root)
            return self.put(fid)

    def look(self):
        if fid := self.pick():
            of = kind(self.s.store[fid])
            what = self.r.choice([k for k in LOOKS if k in seen(self.s, fid) and (
                k in ("starred", "description") or of != "shortcut" and (k != "folderColorRgb" or of == "folder")
                and (k not in ("copyRequiresWriterPermission", "editorsBanned") or of != "folder"))])      # a folder has no such ban
            new = {"description": self.name("about"), "folderColorRgb": self.r.choice(["#ac725e", "#d06b64"])}
            new = {what: new.get(what, not self.s.store[fid].get(what, LOOKS[what]))}
            if what == "editorsBanned":      # one for editors is one for viewers, and ends with it
                new["copyRequiresWriterPermission"] = True
            if new.get("copyRequiresWriterPermission") is False:
                new["editorsBanned"] = False
            return self.put(fid, what == "description", **new)

    def limit(self):
        if fid := self.pick("folder"):
            return self.put(fid, False, **{LIMITED: not self.s.store[fid].get(LIMITED)})

    def shut(self):
        """Google closes a single file, or opens it again: nobody else can."""
        if fid := self.pick("doc", "form", "binary"):
            return self.put(fid, False, **{LIMITED: not self.s.store[fid].get(LIMITED)})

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

    def let_in(self):
        who = self.r.choice([BOB_NEW if self.word else BOB, CLIENT, CAROL if self.word else CLIENT])
        if not any(p["emailAddress"] == who for p in self.s.perms[self.root]):
            self.s.add_permission(self.root, "user", self.r.choice(ROLES[:4]), email=who)
            return self.root

    def _member(self):
        return self.r.choice([p for p in self.s.perms[self.root] if p["emailAddress"] not in (SRC_USER, TGT_USER, ALICE)] or [None])

    def take_out(self):
        if p := self._member():
            self.s.perms[self.root].remove(p)
            return self.root

    def re_role(self):
        if p := self._member():
            p["role"] = self.r.choice([r for r in ROLES[:4] if r != p["role"]])
            return self.root

    def name_drive(self):
        self.s.shared_drives[self.root]["name"] = self.name("drive")
        return self.root

    def close_drive(self):
        rules, what = self.s.shared_drives[self.root].setdefault("restrictions", {}), self.r.choice(CLOSES)
        rules[what] = not rules.get(what)
        return self.root

    def fold(self):
        """As Google does with a share that gives no more than the folder's; in a shared drive it stays. {(item, share)}"""
        if self.s.shared_drives:
            return set()
        worth, out = lambda p: (ROLES.index(p["role"]), p.get("expirationTime") or "9"), set()      # noqa: E731
        for fid, own in list(self.s.perms.items()):
            over = [q for up in gives(self.s, fid) for q in given(self.s, up)]
            for p in list(own):
                if any(q["type"] == p["type"] and q.get("emailAddress") == p.get("emailAddress")
                       and all(a >= b for a, b in zip(worth(q), worth(p))) for q in over):
                    own.remove(p)
                    out.add((fid, f"share:{p.get('emailAddress') or p['type']}"))
        return out

    def work(self, ops, times):
        for _ in range(times):
            op = self.r.choice(ops)
            self.log.append((op, getattr(self, op)()))
            self.folded = self.fold()


class New(Side):
    """The new account. `mine` holds what people did there, {(copy, aspect): value}, and `gone` {copy they deleted: old id}."""

    def __init__(self, *a, db, **kw):
        super().__init__(*a, **kw)
        self.db, self.mine, self.gone, self.own, self.unclear = db, {}, {}, set(), set()

    def _of(self, copy):
        return next((r[0] for r in self.db.conn.execute(
            "SELECT source_id FROM id_mapping WHERE target_id=? AND type<>'limited_folder'", (copy,))), None)

    def _gave(self, copy, who):
        row = self.db.conn.execute("SELECT error_message FROM audit_log WHERE item_type IN ('acl','shared_drive_member') AND "
                                   "status='SUCCESS' AND item_id=?", (f"{self._of(copy)}:{who}",)).fetchone()
        return row and row[0].removeprefix("role=").split(" ")[0]

    def _closed(self, copy):
        """Whether Bitport closed a folder; None for one it found closed on both sides."""
        if copy in self.s.boxes:
            return True
        key = f"limited:{copy}"
        return None if not self.db.setting_due(SRC_USER, key, "by somebody there") else not self.db.setting_due(SRC_USER, key, True)

    def items(self):
        return [*self.s.store, *self.s.shared_drives]

    def unrecorded(self):
        """A write of Bitport's own that no record names: in the owner's name, before they ever signed in."""
        if fid := self.pick("doc", only=lambda m: (m["id"], "content") not in self.mine):
            self.s._revisions[fid].append({"id": self.name("rev"), "modifiedTime": datetime.now(timezone.utc).strftime(TIME),
                                           "lastModifyingUser": {"me": True}})
            self.s._mark(fid)
            return fid

    def work(self, ops, times):
        for _ in range(times):
            was = {f: seen(self.s, f, dates=False, own=True) for f in self.items()}
            super().work(ops, 1)
            for f in set(was) - set(self.items()):
                self.gone[f] = self._of(f)
                self.mine = {k: v for k, v in self.mine.items() if k[0] != f}
            for f in self.items():
                now, before = seen(self.s, f, dates=False, own=True), was.get(f, {})
                self.own |= set() if before else {f}
                for what in {k for k in now.keys() | before.keys() if now.get(k) != before.get(k)}:
                    if what == "folder" and f != self.log[-1][1] and (f, what) not in self.mine:
                        continue      # by the closed folder it lies in
                    self.mine[(f, what)] = now.get(what)
                    if what.startswith("share:") and [r for r, _t in now.get(what) or []] == [self._gave(f, what[6:])]:
                        del self.mine[(f, what)]      # as Bitport gave it again: nobody could tell it from untouched
                    elif what == "limited" and now.get(what) is self._closed(f):
                        del self.mine[(f, what)]
                if (self.log[-1]) == ("move", f):
                    self.mine[(f, "folder")] = now["folder"]
                    self.unclear -= {(f, "folder")}
                    if self.db.conn.execute("SELECT 1 FROM id_mapping WHERE target_id=? AND parent_target_id=?",
                                            (f, self.s.store[f]["parents"][0])).fetchone():
                        self.unclear.add((f, "folder"))      # back where Bitport had put it
            for k in self.folded:      # by what they did to a folder above it, or by moving it: Google's doing, not theirs
                if k[0] != self.log[-1][1] or self.log[-1][0] == "move":
                    self.mine.pop(k, None)
            self.unclear |= {(f, k) for (f, k), v in self.mine.items() if v is None and k.startswith("share:") and k in seen(self.s, f)}

    def undone(self):
        """What they did and a catch-up took back."""
        out = []
        for (f, what), want in self.mine.items():
            if (f, what) in self.unclear:
                continue      # and a share they ended whose folder gave it after all: Google folds one into the other just so
            have = seen(self.s, f, dates=False, own=True).get(what) if f in self.items() else "the copy is gone"
            if what == "time" and ((f, "content") not in self.mine or kind(self.s.store.get(f) or {"mimeType": ""}) == "form"):
                continue      # a time of theirs is kept with an edit; a Form's edit cannot be told from the form editor's own
            if have != want:
                out.append(("taken back: " + what.split(":")[0], self._of(f), f, want, have))
        return out + [("made again", sid, f, None, None) for f, sid in self.gone.items() if sid and self._of(f) != sid]


def left_out(old, new, db, used):
    """What the old side has and the copy does not, unless it is people's own doing there or named for a person."""
    row = lambda t: {"folder": "folder", "shortcut": "shortcut"}.get(kind(t), "file")      # noqa: E731
    copies = {f["id"]: db.get_target_id(SRC_USER, f["id"], row(f)) for f in old.s.store.values()} | {
        old.s.root_id: new.s.root_id, old.root: new.root, **dict(zip(old.bobs, new.bobs))}
    theirs = lambda copy: (copy, "in the bin") in new.mine or copy in new.gone      # noqa: E731
    here_binned = lambda copy: bool(new.s.store[copy].get("trashed"))      # noqa: E731
    out = []
    if old.s.shared_drives:
        there, here = seen(old.s, old.root), seen(new.s, new.root)
        out += [(f"drive {what}", old.root, new.root, there.get(what), here.get(what)) for what in sorted(there.keys() | here.keys())
                if there.get(what) != here.get(what) and (new.root, what) not in new.mine]
    for sid, copy in copies.items():
        m = old.s.store.get(sid) or {}
        if sid in (old.s.root_id, old.root) or m.get("trashed") or theirs(copy):
            continue
        if copy not in new.s.store:
            to = old.s.store[m["shortcutDetails"]["targetId"]] if kind(m) == "shortcut" else {}
            if not (to.get("trashed") and not copies.get(to["id"])):      # it points at what was binned before it ever moved
                out.append(("missing", sid, copy, m["name"], None))
            continue
        if not here_binned(copy) and any(here_binned(up) for up in new.s.above(copy) if up != new.root):
            out.append(("in a folder they binned", sid, copy, None, None))
        named = lambda what, status: (db.get_audit(SRC_USER, sid, what) or {"status": 0})["status"] == status      # noqa: E731
        there, here = seen(old.s, sid, copies, dates=not used), seen(new.s, copy, dates=not used)
        if there.get("closed") and not old.s.shared_drives and there["folder"] in (new.s.root_id, *new.bobs):
            there |= {"closed": False, "folder": new.s.root_id}      # the top of their own Drive lets nobody in
        for what in sorted(k for k in there.keys() | here.keys() if there.get(k) != here.get(k) and (copy, k) not in new.mine):
            if (what == "time" and any(f == copy for f, _ in new.mine)      # what they did moved it
                    or what.startswith("share:") and ((copy, "folder") in new.mine or any(      # what they did to a folder over it
                        up in new.gone or any((up, how) in new.mine for how in (what, "folder", "in the bin", "limited", "closed"))
                        for up in (*new.s.above(copy), *(copies.get(x) for x in old.s.above(sid)))) or {(copy, "limited"), (copy, "closed")} & {*new.mine})
                    or kind(m) == "form" and what in ("content", "time") and named("file_edited_twice", "KEPT_NEW_EDIT")
                    or what.startswith("says:") and (named("comment", "COMMENTS_HELD") or any(
                        f == copy and k.startswith("says:") and v is None for (f, k), v in new.mine.items()))
                    or used and (what in LOOKS or what == "locked" or what == "time" and kind(m) in ("folder", "shortcut"))
                    or what in ("folder", "closed") and any((up, "folder") in new.mine for up in (copy, *(new.s.boxes & {*new.s.store[copy]["parents"]})))
                    or what == "closed" and theirs(there["folder"])
                    or what == "folder" and (theirs(there[what]) or copy in new.s.above(there[what]))):      # nor into itself
                continue
            out.append((what.split(":")[0], sid, copy, there.get(what), here.get(what)))
    for f in new.s.store.values():
        up, seen_ = f, set()
        while up["id"] != new.s.root_id and up["id"] not in seen_:
            seen_.add(up["id"])
            up = new.s.store.get((up.get("parents") or [new.root])[0], new.s.store[new.s.root_id])
        if up["id"] != new.s.root_id:
            out.append(("inside itself", None, f["id"], None, None))
        if f["id"] not in {*copies.values(), *new.own, *new.s.boxes, new.s.root_id} and not f.get("trashed") and not f.get("driveId"):
            out.append(("a copy too many", None, f["id"], None, f["name"]))
    return out


def both_sides(seed, drive, auth, db, settings, monkeypatch, by=None):
    """An old Drive with items in it, or a shared drive, the new one, and what migrates between them."""
    bulk_seed_identities(db, [(BOB, BOB_NEW), (ALICE, ALICE_NEW)])
    settings.transfer_mode, settings.rewrite_drive_links = ("server_side", "download_upload")[seed % 2], False
    monkeypatch.setattr(drive_engine, "MTIME_RECHECK_ROUNDS", 1)
    monkeypatch.setattr(drive_engine, "STAGING_SETTLE_SEC", 0)
    monkeypatch.setattr("resilience.RateLimiter.acquire", lambda self, *a, **k: None)
    rnd, ticks = random.Random(seed), iter(range(100_000))
    src, tgt = auth.source_drive(SRC_USER, writable=True), auth.target_drive(TGT_USER)
    tgt.boxes = set()
    if drive:
        settings.source_admin, settings.target_admin = SRC_USER, TGT_USER
        src.shared_drives["old"] = {"id": "old", "name": "Finance"}
        src.add_permission("old", "user", "organizer", email=(SRC_USER, ALICE)[seed // 2 % 2])      # the administrator need not be in it
        for (side, api, _), svc in list(auth._svcs.items()):      # one drive, whoever looks at it
            for name in (BOB, BOB_NEW, ALICE, ALICE_NEW):
                auth._svcs[(side, api, name)] = src if side == "source" else tgt
    old = Side(src, rnd, lambda: (datetime(2026, 12, 1) + timedelta(minutes=next(ticks))).strftime(TIME), root="old" if drive else None)
    new = New(tgt, rnd, lambda: (datetime.now(timezone.utc) + timedelta(hours=1, seconds=next(ticks))).strftime(TIME), "new-",
              by, db=db)
    for n in () if drive else (1, 2):
        for side, them, there in ((old, BOB, f"bobs{n}"), (new, BOB_NEW, f"bobs{n}-copy")):
            side.s.store[there] = {"id": there, "name": f"Bob's {n}", "mimeType": FOLDER_MIME, "parents": [], "trashed": False,
                                   "modifiedTime": "2024-01-01T00:00:00Z", "owners": [{"emailAddress": them}]}
            side.bobs.append(there)
        db.record_mapping(BOB, f"bobs{n}", f"bobs{n}-copy", "folder")

    def run(delta):
        if drive:
            out = shared_drives.SharedDriveMigrator(auth, db, settings, SRC_USER, TGT_USER, delta).migrate_all(True)
            new.root = next(iter(tgt.shared_drives))
            return out
        quota = DailyQuotaGuard(db, TGT_USER, settings.effective_upload_cap())
        out = drive_engine.DriveMigrator(auth, db, settings, SRC_USER, TGT_USER, quota).run(delta=delta)
        assert repair.place_unreached(auth, db, settings, apply=True)["errors"] == []      # as main._after_drive
        return out
    old.work(["new_folder"], 4)
    old.work(FIRST + (IN_THE_DRIVE[:4] * 2 if drive else []), 12)
    return src, tgt, old, new, run


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("who", ["nobody", "a colleague", "the owner", "nobody in the drive", "a member"])
def test_history(who, seed, auth, db, settings, identity, monkeypatch):
    """`who` works in the copies between the catch-ups; "a colleague": while the copies' owner has not signed in yet. The last
    two in a shared drive; in the others a colleague's folders are there to put things in."""
    used, drive = who in ("the owner", "a member"), who in ("nobody in the drive", "a member")
    src, tgt, old, new, run = both_sides(seed, drive, auth, db, settings, monkeypatch, BOB_NEW if who in ("a colleague", "a member") else None)
    rnd = old.r
    shared, closed = {}, set()      # what the old side shared itself, and closed, as the last catch-up saw it

    def catch_up(delta=True):
        db.__dict__.pop("_not_ended", None)      # asked once a run
        assert used or drive or not account_in_use.in_use(auth, db, SRC_USER, TGT_USER)      # as main asks before each
        for f, what in [k for k, v in new.mine.items() if v is None and k[1].startswith("share:")]:
            if what not in shared.get(new._of(f), ()):
                del new.mine[(f, what)]      # ended there, and the old side has made it since, or neither has it any more
        for f in [f for (f, what), on in new.mine.items() if what == "limited" and not on]:
            if (sid := new._of(f)) not in closed and (src.store.get(sid) or {}).get(LIMITED):
                del new.mine[(f, "limited")]      # they had opened it, and it was closed there since: a change to follow
        closed.clear()
        closed.update(f["id"] for f in src.store.values() if f.get(LIMITED))
        out = run(delta)
        tgt.boxes |= {r[0] for r in db.conn.execute("SELECT target_id FROM id_mapping WHERE type='limited_folder'")}
        shared.update({f: set(seen(src, f, own=True)) for f in [*src.store, *src.shared_drives]})
        for what in [w for f, w in new.mine if f == new.root and not w.startswith("share:")] if drive else ():
            if seen(src, old.root).get(what) == seen(tgt, new.root).get(what):
                del new.mine[(new.root, what)]      # the same on both sides by now: nobody could tell whose it was
        wrong = left_out(old, new, db, used) + new.undone()
        if out.get("failed"):
            wrong += [("failed", None, None, None, r[0]) for r in db.conn.execute("SELECT error_message FROM audit_log WHERE status='FAILED'")]
        for what, sid, copy, want, have in wrong:
            did = lambda side, fid: [op for op, f in side.log if f == fid or op == "--"]      # noqa: E731
            print(f"{what} | old side: {did(old, sid)} | new: {did(new, copy)} | {want} -> {have}")
        assert not wrong, f"history {seed}, {who}: " + ", ".join(sorted({w[0] for w in wrong}))
        old.log.append(("--", None))
        new.log.append(("--", None))
    in_drive = IN_THE_DRIVE if drive else []
    catch_up(False)
    if used and drive:
        auth.directory("target").users().patch(userKey=TGT_USER, body={"lastLoginTime": "2099-01-01T00:00:00Z"}).execute()
    elif used:
        settings.keep_deletions = True
    for _ in range(4):
        old.work(OLD_WORK + in_drive, rnd.randint(1, 6))
        if used or who == "a colleague":
            new.work((OWNERS_WORK if used else COLLEAGUES_WORK) + in_drive, rnd.randint(1, 4))
        catch_up()


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("drive", [False, True], ids=["own Drive", "shared drive"])
def test_the_check_names_every_change_and_the_repair_undoes_it(drive, seed, auth, db, settings, identity, monkeypatch):
    """Right after a migration the one-to-one check names nothing. Then the copies are changed in one thing at a time, and the
    time that change left is hidden: the check names it, by a kind people can read, except a setting somebody there only added
    (lesson 263). The repair puts back what was lost, in a shared drive too, and leaves what a person chose (lesson 267)."""
    src, tgt, _old, new, run = both_sides(seed, drive, auth, db, settings, monkeypatch)
    assert not run(False).get("failed")
    read = verify_sample.Verifier._content

    def content(self, s, t, sid, tid, sm, tm, ev):
        if sid not in src.exports:
            return read(self, s, t, sid, tid, sm, tm, ev)
        ev["opened"] = True      # how a Doc, a Sheet and a Form are read has tests of its own
        return [] if src.exports[sid] == tgt.exports.get(tid) else ["content differs when exported"]
    monkeypatch.setattr(verify_sample.Verifier, "_content", content)

    def form(_from, _to, sid, name, **_):      # the stand-in has no Forms API
        made = tgt.files().create(body={"name": name, "mimeType": native_api.FORM}, fields="id").execute()["id"]
        tgt.exports[made] = src.exports[sid]
        return made, "rebuilt"
    monkeypatch.setitem(native_api.REBUILDERS, native_api.FORM, form)
    auth._svcs |= {("source", "forms", SRC_USER): None, ("target", "forms", TGT_USER): None}
    only_read, found, ledger = copy.copy(settings), {}, sqlite3.connect(":memory:", check_same_thread=False)
    only_read.source_read_only, only_read.transfer_mode = True, "download_upload"      # as every repair runs

    def check():
        found.clear()
        found.update(verify_sample.run(auth, db, settings, [SRC_USER], ("drive",), progress=lambda *_: None)["users"][SRC_USER]["drive"])
        for k, own in (found.get("theirs") or {}).items():      # what its versions call somebody's edit is named too (lesson 326)
            found[k] += own
        out = [found[k] for k in ("differences", "missing", "extras", "duplicates", "notCopied", "errors")]
        out.append((found.get("sharing") or {}).get("external"))
        out.append(drive and tenant_verify.TenantCheck(auth, db, settings).shared_drives()["differences"])
        return json.dumps([x for x in out if x], default=str)
    assert check() == "[]"
    state = ("store", "content", "exports", "perms", "comment_store", "_revisions", "shared_drives")
    was = {f: seen(tgt, f) for f in new.items()}
    db.conn.backup(ledger)
    for op in [*dict.fromkeys(OWNERS_WORK), "unlock", *(IN_THE_DRIVE if drive else ())]:
        before = copy.deepcopy({k: getattr(tgt, k) for k in state})
        new.work([op], 1)
        fid = new.log[-1][1]
        for f, m in tgt.store.items():
            m["modifiedTime"] = before["store"].get(f, m)["modifiedTime"]
        now = {f: seen(tgt, f) for f in new.items()}
        changed = [(k, was.get(f, {}).get(k), now.get(f, {}).get(k)) for f in {*was, *now} for k in {*was.get(f, {}), *now.get(f, {})}
                   if was.get(f, {}).get(k) != now.get(f, {}).get(k)]
        added = [k for k, a, _b in changed if k in LOOKS and a == LOOKS[k] or k in ("locked", *CLOSES) and not a]
        said = check()
        if changed and len(added) == len(changed):
            assert said == "[]", f"{op}: {changed} is theirs, and the check says {said}"
        elif changed:
            name = (before["store"].get(fid) or tgt.store.get(fid) or {"name": "Finance"})["name"]
            assert fid in said or name in said, f"{op} of {fid} {name}: {changed} is not named in {said}"
            for i in [*found["differences"], *found["missing"], *found["notCopied"]]:
                assert known_issues.classify("drive", i) != "unclassified", f"{op}: {i} has no name"
            fix = lambda: verification_repairs.scoped_repair(auth, db, only_read, SRC_USER, {"drive": copy.deepcopy(found)},      # noqa: E731
                                                             progress=lambda *_: None)
            out, touched = fix(), [before["store"].get(f) for f in was if was[f] != now.get(f)]
            if op in THEIRS or drive and all(m and kind(m) == "shortcut" for m in touched):      # those the tenant check alone sees
                made = lambda all_: {(f, k): v for f, x in all_.items() for k, v in x.items()      # noqa: E731
                                     if op != "move" or not k.startswith("share:")}      # its own, which the folder it left had covered
                assert made({f: seen(tgt, f) for f in new.items()}) == made(now), f"{op} of {fid} {name} was theirs: {out}"
            else:
                if (left := check()) != "[]" and op in ("change_role", "unshare"):      # a folder's share took the place of an item's own
                    out, left = fix(), check()
                assert left == "[]", f"{op} of {fid} {name}: {changed} is not put back, {left}: {out}"
        touched = {*tgt.store, *before["store"]}
        for k, v in before.items():
            setattr(tgt, k, v)
        for f in touched:      # Google never gives a version number twice, and says what was deleted
            tgt._mark(f)
        ledger.backup(db.conn)
        db._mapping_cache.clear()
