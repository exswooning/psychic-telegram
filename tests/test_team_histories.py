"""Random work of three people in one old Workspace, judged after the catch-ups that follow it: every item has one current copy, in
its folder or shown there by one shortcut, open to the same people, and neither the check nor the count finds anything to say.
Thousands of these histories found most of what test_several_people names (lessons 295 to 301). HISTORIES=500 plays more than the
suite does, HISTORY=17 that one alone; a failure prints both sides of what is wrong, its records, and who did what."""
import json
import os
import random

import pytest

import finding_repairs
import tally
from config import FOLDER_MIME
from tests.test_several_people import ANN, ANN_NEW, BOB, BOB_NEW, CAROL, CAROL_NEW, WORTH, may, office  # noqa: F401

SEEDS = [int(os.environ["HISTORY"])] if os.getenv("HISTORY") else range(int(os.getenv("HISTORIES", "16")))
NEW = {ANN: ANN_NEW, BOB: BOB_NEW, CAROL: CAROL_NEW}
FIRST = "new_folder new_folder new_folder new_file new_file new_file new_file new_shortcut share share".split()
WORK = ("new_folder new_file new_file new_shortcut edit edit rename move move share share unshare hand hand hand hand "
        "bin unbin bin_folder transfer").split()


class People:
    """Whoever may do a thing does it, as Google lets them. Every operation returns who did it and to what."""

    def __init__(self, o, rnd):
        self.o, self.r, self.n, self.log, self.svc = o, rnd, 0, [], o.old[ANN]
        self.store, self.roots = self.svc.store, {s.root_id for s in o.old.values()}

    def now(self):
        self.n += 1
        return f"2026-12-20T{self.n // 60:02}:{self.n % 60:02}:00Z"

    def items(self, *people, least="reader", kinds=("file", "folder", "shortcut"), beside=()):
        """[(item, who of them may do that much with it)] of what is not in the bin."""
        kind = lambda f: "folder" if f["mimeType"] == FOLDER_MIME else "shortcut" if "shortcutDetails" in f else "file"      # noqa: E731
        return [(i, w) for i, f in self.store.items() if i not in self.roots and i not in beside and kind(f) in kinds and not self.svc.binned(i)
                for w in people or NEW if (got := may(self.o.old[w], i)) and WORTH.index(got) >= WORTH.index(least)]

    def any(self, *people, **kw):
        found = self.items(*people, **kw)
        return self.r.choice(found) if found else (None, None)

    def place(self, who, beside=()):
        return self.any(who, least="writer", kinds=("folder",), beside=beside)[0] if self.r.random() < .7 else None

    def new_file(self):
        who, t = self.r.choice(list(NEW)), self.now()
        return who, self.o.old[who].add_binary(f"f{self.n}.pdf", parent=self.place(who), data=f"data{self.n}".encode(), mtime=t)

    def new_folder(self):
        who, t = self.r.choice(list(NEW)), self.now()
        return who, self.o.old[who].add_folder(f"dir{self.n}", self.place(who), mtime=t)

    def new_shortcut(self):
        to, who = self.any(kinds=("file", "folder"))
        if to:
            t = self.now()
            sid = self.o.old[who].add_shortcut(f"to{self.n}", to, parent=self.place(who))
            self.store[sid]["modifiedTime"] = t
            return who, sid, to

    def edit(self):
        fid, who = self.any(least="writer", kinds=("file",))
        if fid:
            t = self.now()
            self.o.old[who].touch(fid, t, f"data{self.n}".encode(), by=who)
            return who, fid

    def rename(self):
        fid, who = self.any(least="writer")
        if fid:
            t = self.now()
            self.o.old[who].rename(fid, f"name{self.n}")
            self.store[fid]["modifiedTime"] = t
            return who, fid

    def move(self):
        """What is not theirs only out of a folder they may write in, and into another."""
        fid, who = self.any(least="writer")
        if fid:
            up, to = self.store[fid]["parents"][0], self.place(who, {i for i in self.store if fid in [i, *self.svc.above(i)]})
            if may(self.o.old[who], fid) != "owner" and (up in self.roots or may(self.o.old[who], up) not in ("writer", "owner") or not to):
                return None
            self.o.old[who].move(fid, to or self.o.old[who].root_id)
            self.store[fid]["modifiedTime"] = self.now()
            return who, fid, to

    def share(self):
        fid, who = self.any(least="writer", kinds=("file", "folder"))
        other, role = self.r.choice(list(NEW)), self.r.choice(["reader", "writer"])
        if fid and may(self.o.old[other], fid) is None:
            self.o.old[who].add_permission(fid, "user", role, email=other)
            return who, fid, other, role

    def unshare(self):
        rows = [(i, p["emailAddress"]) for i, _ in self.items(ANN, BOB, CAROL) for p in self.svc.perms.get(i, []) if p["role"] != "owner"]
        if rows:
            fid, other = self.r.choice(rows)
            self.svc.remove_permission(fid, other)
            return fid, other

    def hand(self):
        fid, who = self.any(least="owner", kinds=("file", "folder"))
        if fid:
            to = self.r.choice([w for w in NEW if w != who])
            self.o.hand(fid, to, by=who)
            return who, fid, to

    def transfer(self):
        if self.r.random() < .5:
            (by, to), t, before = self.r.sample(list(NEW), 2), self.now(), set(self.store)
            box = self.o.transfer(by, to, shortcuts=self.r.random() < .5)
            for i in set(self.store) - before:
                self.store[i]["modifiedTime"] = t
            return by, to, box

    def bin(self, kinds=("file", "shortcut")):
        fid, who = self.any(least="owner", kinds=kinds)
        if fid:
            self.svc.trash(fid)
            return who, fid

    def bin_folder(self):
        return self.bin(("folder",)) if self.r.random() < .5 else None

    def unbin(self):
        found = [i for i, f in self.store.items() if f.get("trashed") and not self.svc.binned(f["parents"][0])]
        if found:
            fid = self.r.choice(found)
            self.store[fid]["trashed"] = False
            self.svc._mark(fid)
            return fid

    def work(self, ops, times):
        for _ in range(times):
            op = self.r.choice(ops)
            self.log.append((op, getattr(self, op)()))


def judge(o, w):
    """[(item, what is wrong with it in the new Workspace)]"""
    out, used, new, copy = [], set(), o.new[ANN_NEW].store, o.db.target_for_source_id
    can = lambda svc, i: {"owner": "writer"}.get(may(svc, i), may(svc, i))      # noqa: E731 - its copy may be another's
    for fid, f in w.store.items():
        if fid in w.roots or w.svc.binned(fid):
            continue
        current = [r for r in o.db.copies_of(fid) if r["target_id"] in new and not new[r["target_id"]].get("trashed") and not r["outdated"]]
        if len(current) != 1:
            out.append((fid, "current copies", [r["source_user"] for r in current]))
            continue
        tid, up = current[0]["target_id"], f["parents"][0]
        c, goal = new[tid], copy(f["shortcutDetails"]["targetId"]) if "shortcutDetails" in f else tid
        there = seen = tid
        if up not in w.roots and c["parents"][0] != copy(up):      # its owner may not write there: one shortcut shows it
            row = o.db.get_audit(current[0]["source_user"], fid, "folder_shortcut")
            there = json.loads(row["error_message"])["shortcut"] if row else None
            used.add(there)
            sign = new.get(there) or {"parents": []}
            if (may(o.old[f["owners"][0]["emailAddress"]], up) in ("writer", "owner") or sign["parents"] != [copy(up)] or sign.get("trashed")
                    or sign["shortcutDetails"]["targetId"] != goal):
                out.append((fid, "lies in", new[c["parents"][0]]["name"], "and not in", w.store[up]["name"], "which shows", sign))
                continue
            seen = there if "shortcutDetails" in f else tid      # Google makes no shortcut to a shortcut: the folder has its like
        for what, old, now in [("name", f["name"], c["name"]), ("content", w.svc.content.get(fid), o.new[ANN_NEW].content.get(tid)),
                               ("points at", "shortcutDetails" in f and goal, "shortcutDetails" in f and c["shortcutDetails"]["targetId"]),
                               *((f"{p} may", can(o.old[p], fid), can(o.new[n], tid if f["owners"][0]["emailAddress"] == p else seen))
                                 for p, n in NEW.items())]:
            if old != now:
                out.append((fid, what, old, "and there", now))
    for sid in {s for s in o.db.own_shortcuts() if not new[s].get("trashed")} - used:
        for r in o.db.conn.execute("SELECT item_id, error_message FROM audit_log WHERE item_type='folder_shortcut'"):
            if json.loads(r[1])["shortcut"] == sid and not w.svc.binned(r[0]):
                out.append((r[0], "a shortcut nobody needs", sid))
    return out


def picture(o, w, wrong):
    """Both sides of each of these items and of the folders above them, their records, and the whole history."""
    def line(people, i):
        svc = next(iter(people.values()))
        f = svc.store[i]
        ups = " < ".join(f"{svc.store[u]['name']} of {svc.store[u]['owners'][0]['emailAddress']}" for u in svc.above(i))
        return (f"{i} {f['name']} of {f['owners'][0]['emailAddress']}{' BINNED' if svc.binned(i) else ''} in {ups}, open to "
                + str({p: may(s, i) for p, s in people.items()}))
    out = [*wrong, ""]
    for fid in dict.fromkeys(x for r in wrong if r[0] in w.store for x in [r[0], *w.svc.above(r[0])] if x not in w.roots):
        out.append("OLD " + line(o.old, fid))
        for r in o.db.copies_of(fid):
            out.append(f"  {'outdated' if r['outdated'] else 'current'} copy of {r['source_user']}: "
                       + (line(o.new, r["target_id"]) if r["target_id"] in o.new[ANN_NEW].store else "GONE"))
        out += ["    " + str(tuple(a)) for a in o.db.conn.execute(
            "SELECT source_user, item_id, item_type, status, error_message FROM audit_log WHERE item_id=? OR item_id LIKE ? || ':%'", (fid, fid))]
    return "\n".join(map(str, [*out, "", *w.log]))


@pytest.mark.parametrize("seed", SEEDS)
def test_history(seed, office):  # noqa: F811
    o, rnd = office, random.Random(seed)
    w = People(o, rnd)
    w.work(FIRST, rnd.randint(6, 14))
    o.go(False)
    o.go()
    for day in range(rnd.randint(1, 4)):
        w.log.append(("-- day", day))
        w.work(WORK, rnd.randint(1, 5))
        o.order = rnd.choice([1, -1])
        o.go()
        for _ in range(2):      # of folders in one another, each handed over, one settles in each catch-up
            o.go()
            for who, new in NEW.items():      # what a shortcut points at cannot be changed: the repair after the check makes it anew
                astray = [d for d in o.check(who, new)["differences"] if d["diffs"] == ["shortcut target differs"]]
                if astray:
                    assert not finding_repairs.recopy_missing_drive(o.auth, o.db, o.settings, who, {"differences": astray}, apply=True)["errors"]
            if not (wrong := judge(o, w)):
                break
        assert not wrong, picture(o, w, wrong)
        for who, new in NEW.items():
            res = o.check(who, new)
            said = [(r.get("source") or r.get("id"), who, k, r) if isinstance(r, dict) else ("", who, k, r)
                    for k in ("differences", "missing", "extras", "duplicates", "errors", "unverified") for r in res[k]]
            assert not said, picture(o, w, said)
            services = tally.tally_user(o.auth, o.settings, o.db, who, new)["services"]
            wrong = {k: x for k, x in services.items() if x["surplus"] or x["parity"] not in (1.0, None)}
            assert not wrong, picture(o, w, [("", who, "the count", wrong)])
