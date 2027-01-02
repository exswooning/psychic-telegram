"""Weeks of a client without an administrator, at random: people work in the old account and in the new one, sign in late or stop
letting Bitport in, lose licences, services and accounts, Google does not answer, the power goes, a catch-up runs every half hour, and
in one story of three the domain changes over at the end. After every day the new accounts hold what they should, what somebody did
in their new one is as they left it, the page says nothing that is not so, and no alarm is left standing.

Weeks like these found most of lessons 302 to 328. The suite plays few, for each takes most of a minute: after any change on this
route play 60 new ones, `HISTORY=100-159 .venv/bin/python -m pytest tests/test_adminless_histories.py -n 8`. A failure prints who did
what; to play one again put PYTHONHASHSEED=0 before HISTORY=17, for the order of a set is drawn anew by every Python."""
import base64
import contextlib
import json
import os
import random
import re
import sqlite3
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import pytest

from tests.fakes import FakeProcessKilled
from tests.test_adminless_rehearsal import (NEW, OLD, STARTER, THEIRS, Job, at, bitport, company, given, jobs, mail,  # noqa: F401
                                            started, they_move)


def _seeds(said):      # "17", "64-127", "3,9,20"
    return [n for part in said.split(",") for n in range(int(part.split("-")[0]), int(part.split("-")[-1]) + 1)]


SEEDS = _seeds(os.getenv("HISTORY") or f"0-{int(os.getenv('HISTORIES', '3')) - 1}")
ALL = ("ann", "ben", "cat", "dan")
LOCK = threading.Lock()
# What can happen on a day, as often as it stands here. Everything in the old accounts, and around them:
DAYS = ("file file file folder edit edit rename move bin share share unshare letter letter read meeting contact task "
        "sign_in sign_in sign_in_twice withdraw take_in take_in take_in check_now delete_account bring_back bring_back no_seats hiccup hiccup group "
        "unletter remeet unmeet recontact uncontact retask untask listing unlist comment comment letter task meeting drive_file drive_edit hour "
        "take_licence give_back give_back switch_off switch_off switch_on switch_on switch_on looks_in").split()
# ... what people do in their new ones while the catch-ups go on ...
WORK = ("n_edit n_edit n_rename n_move n_bin n_share n_unshare n_archive n_trash n_done n_retask n_untask n_recontact n_uncontact "
        "n_remeet n_unmeet n_own n_own n_own n_unlist").split() * 2
OUTAGES = ["outage"] * 4 + ["power_cut"] * 2
BINS = ["emptied"] * 3      # Google empties a bin after 30 days


class Weeks:
    """What people of the old company do, what happens to their accounts, and what whoever runs the migration presses."""

    def __init__(self, c, rnd):
        self.b, self.w, self.r, self.n, self.log = c.b, c.w, rnd, 0, []
        self.signed, self.taken, self.ended, self.gone, self.bare = {"ann", "ben"}, {"ann", "ben"}, set(), {}, set()
        self.ops = DAYS + WORK * (rnd.random() < .6) + OUTAGES * (rnd.random() < .4) + BINS * (rnd.random() < .5)
        self.all_in = rnd.random() < .2      # everybody is in their new account from the first day
        self.theirs = {}      # {(who, what, old id or own, …): how they left it}
        self.out, self.fuse, self.dead = False, None, None      # something did not answer today; how long the power lasts; the job it ended
        plain = self.w.may

        def may(*a):
            self.burn()
            return plain(*a)
        self.w.may = may
        self.sales = c.sales

    def now(self):
        """When something is done in the old account, as Google says it. Its clock and ours may differ by a minute, which a check
        allows for: so it was 61 seconds ago, and always in a later second than the last check began in."""
        self.n += 1
        last = max((json.loads(v)["at"] for (v,) in self.b.ledger("SELECT updated FROM event_stamps WHERE event_key LIKE 'checked:%'")), default="")
        while datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") <= last:
            time.sleep(.05)
        return (datetime.now(timezone.utc) - timedelta(seconds=61)).strftime("%Y-%m-%dT%H:%M:%S.") + f"{self.n % 1000:03d}Z"

    def old_of(self, n):
        return self.w.today["source"].get(at(n, OLD), at(n, OLD))

    def new_of(self, n):
        return self.w.today["target"].get(at(n, NEW), at(n, NEW))

    def lacks(self, n, api):
        return (self.old_of(n), api) in self.w.off

    # -- a power cut: nothing is asked any more, nothing is written any more, and the job is gone
    def burn(self):
        job = next((j for j in reversed(Job.all) if j.returncode is None), None)
        if job is None or self.fuse is None and self.dead is None:
            return
        with LOCK:
            if self.dead is None:
                self.fuse -= 1
                if self.fuse > 0:
                    return
                self.fuse, self.dead, ledger = None, job, sqlite3.connect(":memory:", check_same_thread=False)
                with contextlib.closing(sqlite3.connect(self.ledger())) as c:
                    c.backup(ledger)
                up = job.over.set

                def over():
                    with contextlib.closing(sqlite3.connect(self.ledger(), timeout=30)) as c:
                        ledger.backup(c)
                    job.returncode, self.dead = -9, None
                    self.log.append(("   the power was cut during", jobs()[Job.all.index(job)][0]))
                    up()
                job.over.set = over
        raise FakeProcessKilled("the power is out")

    def ledger(self):
        from config import Settings
        return Settings(account_id=self.b.aid).db_path

    def power_cut(self):
        self.fuse = self.r.choice([self.r.randint(1, 60), self.r.randint(60, 900)])
        self.out = True
        return self.fuse

    def pick(self, among):
        among = list(among)
        return self.r.choice(among) if among else None

    def mine(self, d, folders=None):
        return [i for i, f in d.store.items() if i != d.root_id and not d.binned(i) and not d.drive_of(i)
                and f.get("owners") == [{"emailAddress": d.owner}] and (folders is None or f["mimeType"].endswith(".folder") == folders)]

    def one(self, folders=None):
        who = self.pick(ALL)
        d = self.w.old("drive", who)
        return who, d, self.pick(self.mine(d, folders))

    # -- their files
    def file(self):
        who, d, box = self.one(True)
        t = self.now()
        fid = d.add_binary(f"file{self.n}.pdf", self.pick([None, box]), f"data{self.n}".encode(), mtime=t)
        return who, d.store[fid]["name"]

    def folder(self):
        who, d, box = self.one(True)
        t = self.now()
        d.add_folder(f"box{self.n}", self.pick([None, box]), mtime=t)
        return who, f"box{self.n}"

    def edit(self):
        who, d, fid = self.one(False)
        if fid and fid in d.content:
            t = self.now()
            d.touch(fid, t, f"new{self.n}".encode(), by=d.owner)
            return who, d.store[fid]["name"]

    def rename(self):
        who, d, fid = self.one()
        if fid:
            t = self.now()
            was = d.store[fid]["name"]
            d.rename(fid, f"name{self.n}")
            d.store[fid]["modifiedTime"] = t
            return who, was, f"name{self.n}"

    def move(self):
        who, d, fid = self.one()
        to = fid and self.pick([d.root_id, *(i for i in self.mine(d, True) if fid not in [i, *d.above(i)])])
        if to:
            d.move(fid, to)
            d.store[fid]["modifiedTime"] = self.now()
            return who, d.store[fid]["name"], d.store[to]["name"]

    def bin(self):
        who, d, fid = self.one()
        if fid:
            d.trash(fid)
            return who, d.store[fid]["name"]

    def share(self):
        who, d, fid = self.one()
        other = self.pick([x for x in ALL if x != who] + ["x@partner.com"])
        address = other if "@" in other else self.w.today["source"].get(at(other, OLD), at(other, OLD))
        if fid and address not in [p.get("emailAddress") for p in d.perms.get(fid, [])]:
            d.add_permission(fid, "user", self.pick(["reader", "writer"]), email=address)
            d.store[fid]["modifiedTime"] = self.now()
            self.theirs.pop((who, "shut", fid, other), None)
            self.theirs.pop((who, "open", fid, other), None)
            return who, d.store[fid]["name"], other

    def unshare(self):
        who = self.pick(ALL)
        d = self.w.old("drive", who)
        rows = [(i, p["emailAddress"]) for i in self.mine(d) for p in d.perms.get(i, []) if p.get("role") != "owner" and p.get("emailAddress")]
        if rows:
            fid, other = self.pick(rows)
            d.remove_permission(fid, other)
            if self.r.random() < .5:      # whether the end of a share moves a file's time was never measured
                d.store[fid]["modifiedTime"] = self.now()
            return who, d.store[fid]["name"], other

    # -- their mail, meetings, contacts and to-do lists
    def link(self, often=.5):
        """"" or the address of somebody's file, whoever that is."""
        fid = self.one(False)[2] if self.r.random() < often else None
        return f"https://drive.google.com/file/d/{fid}/view" if fid else ""

    def letter(self):
        who, t, link, how = self.pick(ALL), self.now(), self.link(), self.r.random()
        body = f'<a href="{link}">it</a>' if link else "text"
        raw = dated(mail("x@partner.com", at(who, OLD), f"letter{self.n}", body, f"l{self.n}"))
        if how < .3:
            raw = re.sub(rb"Message-ID: [^\r]*\r\n", b"", raw)
        elif how < .6:
            head, text = raw.split(b"\r\n\r\n", 1)
            raw = head + b"\r\nContent-Transfer-Encoding: base64\r\n\r\n" + base64.encodebytes(text).replace(b"\n", b"\r\n")
        self.w.old("gmail", who).add_message(raw, ["INBOX"])
        return who, f"letter{self.n}", t, link, "no id" if how < .3 else "encoded" if how < .6 else ""

    def read(self):
        who = self.pick(ALL)
        g = self.w.old("gmail", who)
        m = self.pick(g.messages)
        if m:
            g.relabel(m, **({"remove": ("INBOX",)} if "INBOX" in g.messages[m]["labelIds"] else {"add": ("STARRED",)}))
            return who, m

    def meeting(self):
        who, t, link = self.pick(ALL), self.now(), self.link()
        c = self.w.old("calendar", who)
        e = c.add_event(f"meeting{self.n}", ical=f"m{self.n}@google.com", updated=t)
        if link:
            c.edit_event(e, description=f"read {link}", updated=t)
        return who, f"meeting{self.n}", link

    def contact(self):
        who, t = self.pick(ALL), self.now()
        self.w.old("people", who).add_contact(f"person{self.n}", email=f"p{self.n}@partner.com", updated=t)
        return who, f"person{self.n}", t

    def task(self):
        who, t, link = self.pick(ALL), self.now(), self.link()
        todo = self.w.old("tasks", who)
        ls = self.pick(todo.lists)
        x = todo.add_task(ls, f"task{self.n}", updated=t)
        if link:
            todo.edit_task(ls, x, updated=t, notes=f"read {link}")
        return who, f"task{self.n}", t, link, "in", todo.lists[ls]["title"]

    def listing(self):
        who, t = self.pick(ALL), self.now()
        todo = self.w.old("tasks", who)
        todo.add_task(todo.add_list(f"list{self.n}"), f"task{self.n}", updated=t)
        return who, f"list{self.n}", t

    def unlist(self):
        """A whole to-do list is deleted; the first one, which Google gives everybody, never can be."""
        who = self.pick(ALL)
        todo = self.w.old("tasks", who)
        ls = self.pick(list(todo.lists)[1:])
        if ls:
            return who, todo.lists.pop(ls)["title"], [t["title"] for t in todo.task_store.pop(ls, [])]

    def comment(self):
        who, d, fid = self.one(False)
        if fid:
            by, t, link = self.pick(ALL), self.now(), self.link(.4)
            d.comment_on(fid, f"note{self.n} {link}".strip(), t, self.w.names[at(by, OLD)])
            return who, d.store[fid]["name"], f"note{self.n}", "by", by, link

    # -- the company's shared drive
    def told(self, d, *ids):
        """Everybody who is in it sees the same."""
        for n in ALL:
            x = self.w.old("drive", n)
            if x is not d and self.sales in x.shared_drives:
                for what in ("store", "content", "perms", "_revisions"):
                    getattr(x, what).update({i: getattr(d, what)[i] for i in ids if i in getattr(d, what)})
                for i in ids:
                    x._mark(i)

    def drive_file(self):
        t, d = self.now(), self.w.old("drive", "ann")
        fid = d.add_binary(f"shared{self.n}.pdf", self.sales, f"s{self.n}".encode(), mtime=t)
        d.store[fid]["lastModifyingUser"] = {"emailAddress": at("ben", OLD)}
        self.told(d, fid)
        return d.store[fid]["name"]

    def drive_edit(self):
        d = self.w.old("drive", "ann")
        fid = self.pick(i for i in d.store if i != self.sales and d.drive_of(i) == self.sales and not d.binned(i))
        if fid:
            t = self.now()
            d.touch(fid, t, f"new{self.n}".encode(), by=at("ben", OLD))
            self.told(d, fid)
            return d.store[fid]["name"]

    # -- and what becomes of those
    def unletter(self):
        who = self.pick(ALL)
        g = self.w.old("gmail", who)
        m = self.pick(g.messages)
        if m:
            g.remove_message(m)
            return who, m

    def one_meeting(self):
        """One of their own, and every calendar that shows it."""
        who = self.pick(ALL)
        c = self.w.old("calendar", who)
        e = self.pick(e for e in c.store.values() if e["status"] != "cancelled" and (e.get("organizer") or {}).get("email", c.owner) == c.owner)
        return who, e and e["summary"], [(x, i) for n in ALL for x in [self.w.old("calendar", n)] for i, o in x.store.items()
                                         if e and o["iCalUID"] == e["iCalUID"]]

    def remeet(self):
        who, was, seen = self.one_meeting()
        if seen:
            t = self.now()
            for c, i in seen:
                c.edit_event(i, summary=f"moved{self.n}", updated=t)
                key = (name_of(c.owner), "meeting", f"primary::{i}")
                if self.theirs.get(key):
                    del self.theirs[key]
            return who, was, f"moved{self.n}"

    def unmeet(self):
        who, was, seen = self.one_meeting()
        if seen:
            t = self.now()
            for c, i in seen:
                c.cancel_event(i, updated=t)
            return who, was

    def recontact(self):
        who = self.pick(ALL)
        p = self.w.old("people", who)
        r = self.pick(p.contacts)
        if r:
            t = self.now()
            was = p.contacts[r]["names"][0]["givenName"]
            p.edit_contact(r, f"renamed{self.n}", updated=t)
            return who, was, f"renamed{self.n}"

    def uncontact(self):
        who = self.pick(ALL)
        p = self.w.old("people", who)
        r = self.pick(p.contacts)
        if r:
            was = p.contacts[r]["names"][0]["givenName"]
            p.remove_contact(r)
            return who, was

    def retask(self, gone=False):
        who = self.pick(ALL)
        todo = self.w.old("tasks", who)
        here = [(ls, t) for ls, ts in todo.task_store.items() for t in ts if not t.get("deleted")]
        if here:
            (ls, t), at_ = self.pick(here), self.now()
            was = t["title"]
            todo.delete_task(ls, t["id"], updated=at_) if gone else todo.edit_task(ls, t["id"], updated=at_, title=f"retask{self.n}")
            return who, was, "deleted" if gone else f"retask{self.n}"

    def untask(self):
        return self.retask(gone=True)

    # -- their sign-ins
    def sign_in(self):
        who = self.pick([n for n in ALL if n not in self.signed or n in self.ended])
        if who:
            said = self.b.sign_in(who).text
            assert "is connected" in said, said[-600:]
            self.signed.add(who)
            self.ended.discard(who)
            return who

    def sign_in_twice(self):
        who = self.pick(self.signed - self.ended)
        if who:
            assert "is connected" in self.b.sign_in(who).text
            return who

    def withdraw(self):
        who = self.pick(self.signed - self.ended)
        if who:
            self.b.withdraw(who)
            self.ended.add(who)
            return who

    # -- what whoever runs it presses
    def take_in(self):
        new = sorted(self.signed - self.taken - self.ended)
        if new:
            self.b.post("identities/auto-map", include_missing=True)
            self.b.settle()
            r = self.b.post("migrate/start", services=["all"], users=[at(n, OLD) for n in new], dry_run=False)
            self.b.settle()
            self.taken |= set(new)
            return new, r.get("detail")

    def check_now(self):
        self.b.post("one-to-one/run", limit=0)
        self.b.settle()
        return jobs()[-1]

    # -- the new Workspace
    def delete_account(self):
        who = self.pick([n for n in self.taken if n not in self.gone and at(n, NEW) in self.w.accounts])
        if who:
            self.gone[who] = self.w.accounts.pop(at(who, NEW))
            return who

    def bring_back(self):
        who = self.pick(self.gone)
        was = who and self.gone.pop(who)
        if who and at(who, NEW) not in self.w.accounts:      # made again meanwhile: Google gives no address twice
            self.w.accounts[at(who, NEW)] = was
            return who

    def take_licence(self):
        who = self.pick([n for n in self.taken if self.w.licences.get(self.new_of(n))])
        if who:
            self.w.licences[self.new_of(who)] = None
            self.bare.add(who)
            return who

    def give_back(self):
        who = self.pick([n for n in self.bare if self.new_of(n) in self.w.accounts])
        if who:
            self.w.licences[self.new_of(who)] = STARTER
            self.bare.discard(who)
            return who

    def switch_off(self):
        api = self.pick(["drive", "gmail", "calendar", "tasks"])
        who = self.pick(["everybody", *ALL, *ALL])
        self.w.off |= {(self.old_of(n), api) for n in (ALL if who == "everybody" else [who])}
        return who, api

    def switch_on(self):
        was = sorted({api for _, api in self.w.off})
        api = self.pick(was)
        if api:
            self.w.off = {x for x in self.w.off if x[1] != api}
            return api

    def hour(self):
        import api_server
        return api_server._grant_owed_everywhere()

    def emptied(self):
        """A month is over: what lies in a bin, in the old accounts or the new ones, is gone for good."""
        n = 0
        for side in (self.w.old, self.w.new):
            for who in ALL:
                d, g = side("drive", who), side("gmail", who)
                for i in [i for i in d.store if d.binned(i)]:
                    for kept in (d.store, d.content, d.perms):
                        kept.pop(i, None)
                    n += 1
                for m in [m for m, x in g.messages.items() if "TRASH" in x["labelIds"]]:
                    g.remove_message(m)
                    n += 1
        return n

    def looks_in(self):
        """Somebody opens their new account, and only looks."""
        who = self.pick([n for n in self.taken if self.new_of(n) in self.w.accounts])
        if who:
            self.w.accounts[self.new_of(who)]["lastLoginTime"] = (datetime.now(timezone.utc) + timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            return who

    # -- what they do in their new accounts: it stays as they leave it
    def later(self):
        self.n += 1
        return (datetime.now(timezone.utc) + timedelta(hours=2, minutes=self.n)).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    def at_work(self, api):
        who = self.pick([n for n in sorted(self.taken) if self.new_of(n) in self.w.accounts and self.w.licences.get(self.new_of(n))])
        if who:
            self.w.accounts[self.new_of(who)]["lastLoginTime"] = (datetime.now(timezone.utc) + timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        return who, who and self.w.new(api, who)

    def came(self, who, *kinds):
        """{old id: new id} of what was migrated for them."""
        return dict(self.b.ledger(f"SELECT source_id, target_id FROM id_mapping WHERE source_user=? AND type IN ({','.join('?' * len(kinds))})",
                                  self.old_of(who), *kinds))

    def n_items(self, folders=None):
        who, d = self.at_work("drive")
        return who, d, [(s, t) for s, t in self.came(who, "file", "folder").items() if t in d.store and not d.binned(t) and not d.drive_of(t)
                        and (folders is None or d.store[t]["mimeType"].endswith(".folder") == folders)] if who else []

    def n_edit(self):
        who, d, here = self.n_items(False)
        s, t = self.pick([x for x in here if x[1] in d.content]) or (None, None)
        if t:
            when = self.later()
            d.touch(t, when, f"theirs{self.n}".encode(), by=d.owner)
            self.theirs[who, "content", s] = f"theirs{self.n}".encode()
            return who, d.store[t]["name"]

    def n_rename(self):
        who, d, here = self.n_items()
        s, t = self.pick(here) or (None, None)
        if t:
            when, was = self.later(), d.store[t]["name"]
            d.rename(t, f"theirs{self.n}")
            d.store[t]["modifiedTime"] = when
            self.theirs[who, "name", s] = f"theirs{self.n}"
            return who, was, f"theirs{self.n}"

    def n_move(self):
        who, d, here = self.n_items()
        s, t = self.pick(here) or (None, None)
        to = t and self.pick([x for x in [d.root_id, *(b for a, b in here if d.store[b]["mimeType"].endswith(".folder") and t not in [b, *d.above(b)])]
                              if [x] != d.store[t]["parents"]])
        if to:
            d.move(t, to)
            self.theirs[who, "place", s] = to
            return who, d.store[t]["name"], d.store[to]["name"]

    def n_bin(self):
        who, d, here = self.n_items()
        s, t = self.pick(here) or (None, None)
        if t:
            for a, c in self.came(who, "file", "folder").items():
                if c == t or c in d.store and t in d.above(c):
                    self.theirs[who, "gone", a] = True
            d.trash(t)
            return who, d.store[t]["name"]

    def n_share(self):
        who, d, here = self.n_items()
        s, t = self.pick(here) or (None, None)
        other = self.pick([x for x in ALL if x != who and self.new_of(x) in self.w.accounts] + ["x@partner.com"])
        address = other if "@" in other else self.new_of(other)
        if t and address not in [p.get("emailAddress") for p in d.perms.get(t, [])]:
            role = self.pick(["reader", "writer"])
            d.add_permission(t, "user", role, email=address)
            self.theirs.pop((who, "shut", s, other), None)
            self.theirs[who, "open", s, other] = role
            return who, d.store[t]["name"], other, role

    def n_unshare(self):
        who, d, here = self.n_items()
        rows = [(s, t, p["emailAddress"]) for s, t in here for p in d.perms.get(t, []) if p.get("role") != "owner" and p.get("emailAddress")]
        if rows:
            s, t, address = self.pick(rows)
            d.remove_permission(t, address)
            self.theirs.pop((who, "open", s, name_of(address)), None)
            self.theirs[who, "shut", s, name_of(address)] = True
            return who, d.store[t]["name"], address

    def n_archive(self, gone=False):
        who, g = self.at_work("gmail")
        t = who and self.pick([t for t in self.came(who, "message").values() if t in g.messages and "INBOX" in g.messages[t]["labelIds"]])
        if t:
            subject = text_of(g.messages[t])[0]
            g.relabel(t, add=("TRASH",) if gone else (), remove=("INBOX",))
            self.theirs[who, "letter", subject] = "gone" if gone else "archived"
            return who, subject

    def n_trash(self):
        return self.n_archive(gone=True)

    def n_remeet(self, gone=False):
        who, c = self.at_work("calendar")
        s, t = self.pick([(s, t) for s, t in self.came(who, "event").items() if t in c.store and c.store[t]["status"] != "cancelled"] if who else []) or (None, None)
        if t:
            was, when = c.store[t]["summary"], self.later()
            c.cancel_event(t) if gone else c.edit_event(t, updated=when, summary=f"theirs{self.n}")
            self.theirs[who, "meeting", s] = None if gone else f"theirs{self.n}"
            return who, was, self.theirs[who, "meeting", s]

    def n_unmeet(self):
        return self.n_remeet(gone=True)

    def n_recontact(self, gone=False):
        who, p = self.at_work("people")
        s, t = self.pick([(s, t) for s, t in self.came(who, "contact").items() if t in p.contacts] if who else []) or (None, None)
        if t:
            was, when = p.contacts[t]["names"][0]["givenName"], self.later()
            p.remove_contact(t) if gone else p.edit_contact(t, f"theirs{self.n}", updated=when)
            self.theirs[who, "contact", s] = None if gone else f"theirs{self.n}"
            return who, was, self.theirs[who, "contact", s]

    def n_uncontact(self):
        return self.n_recontact(gone=True)

    def n_done(self, **how):
        who, todo = self.at_work("tasks")
        ids = self.came(who, "task") if who else {}
        ls, t, s = self.pick([(ls, t, s) for ls, ts in todo.task_store.items() for t in ts for s, i in ids.items() if i == t["id"] and not t.get("deleted")]
                             if who else []) or (None,) * 3
        if t:
            was, when = t["title"], self.later()
            how = {"title": f"theirs{self.n}"} if how.get("title") else how or {"status": "completed"}
            todo.edit_task(ls, t["id"], updated=when, **how)
            self.theirs[who, "task", s] = {**(self.theirs.get((who, "task", s)) or {}), **how}
            return who, was, how

    def n_retask(self):
        return self.n_done(title=True)

    def n_untask(self):
        return self.n_done(deleted=True)

    def n_unlist(self):
        who, todo = self.at_work("tasks")
        lists = {t: s for s, t in self.came(who, "task_list").items() if t in list(todo.lists)[1:]} if who else {}
        ls = self.pick(lists)
        if ls:
            tasks = {t: s for s, t in self.came(who, "task").items()}
            name, had = todo.lists.pop(ls)["title"], todo.task_store.pop(ls, [])
            self.theirs[who, "list", lists[ls]] = True
            for t in had:
                if t["id"] in tasks:
                    self.theirs[who, "task", tasks[t["id"]]] = {"deleted": True}
                else:
                    self.theirs = {a: b for a, b in self.theirs.items() if not (a[0] == who and a[1] == "own" and b == t["title"])}
            return who, name, [t["title"] for t in had]

    def n_own(self):
        """Something of their own, which the old account knows nothing of."""
        what = self.pick(["drive", "gmail", "calendar", "people", "tasks"])
        who, x = self.at_work(what)
        if not who:
            return None
        when, name = self.later(), f"own{self.n}"
        if what == "drive":
            box = self.pick([None, *(i for i, f in x.store.items() if f["mimeType"].endswith(".folder") and i != x.root_id and not x.binned(i) and not x.drive_of(i))])
            i = x.add_binary(f"{name}.pdf", box, name.encode(), mtime=when)
        elif what == "gmail":
            i = x.add_message(dated(mail("x@partner.com", self.new_of(who), name, "text", name), 7200), ["INBOX"])
        elif what == "calendar":
            i = x.add_event(name, ical=f"{name}@google.com", updated=when)
        elif what == "people":
            i = x.add_contact(name, email=f"{name}@partner.com")
        else:
            i = x.add_task(next(iter(x.lists)), name, updated=when)
        self.theirs[who, "own", what, i or name] = name
        return who, what, name

    def no_seats(self):
        self.w.seats = sum(1 for s in self.w.licences.values() if s) if self.w.seats == 50 else 50
        return self.w.seats

    def hiccup(self):
        who = self.pick(ALL)
        api, method = self.pick([("drive", "files.list"), ("drive", "files.copy"), ("drive", "files.create"), ("gmail", "messages.import"),
                                 ("gmail", "messages.list"), ("calendar", "events.import"), ("calendar", "events.list"), ("people", "people.createContact"),
                                 ("tasks", "tasks.insert"), ("tasks", "tasks.list")])
        side = self.pick([self.w.old, self.w.new])
        status, reason = self.pick([(500, "backendError"), (503, "backendError"), (429, "rateLimitExceeded"), (403, "userRateLimitExceeded")])
        svc, times = side(api, who), self.r.randint(1, 3)
        times = min(times, 3 - len(svc._faults[method]))      # four tries is what every caller makes
        svc.fail_next(method, status, reason, times)
        return who, side.__name__, method, status, times

    def outage(self):
        """Something that was ever asked of anybody gets no answer, for longer than any caller tries: the run fails on it, and a
        later one has to make it good."""
        tenant, api, user = self.pick(sorted(key for key, v in self.w.held._svcs.items() if getattr(v, "calls", None)))
        svc = self.w.held._svcs[(tenant, api, user)]
        method = self.pick(sorted({n for n, _ in svc.calls}))
        status, reason = self.pick([(500, "backendError"), (503, "backendError"), (403, "userRateLimitExceeded")])
        svc.fail_next(method, status, reason, self.r.choice([5, 9, 30]))
        self.out = True
        return tenant, api, user, method, status

    def group(self):
        g = self.w.old_groups[at("team", OLD)]
        who = self.pick(ALL)
        if at(who, OLD) in g:
            g.pop(at(who, OLD))
        else:
            g[at(who, OLD)] = "MEMBER"
        return who, at(who, OLD) in g

    def work(self, times):
        for _ in range(times):
            op = self.r.choice(self.ops)
            self.log.append((op, getattr(self, op)()))


def dated(raw, ahead=-61):
    """An email that came just now."""
    return raw.replace(b"Tue, 01 Dec 2026 10:00:00 +0000", format_datetime(datetime.now(timezone.utc) + timedelta(seconds=ahead)).encode())


def name_of(address):
    """Who that is, whatever their address is today."""
    a = address.lower()
    return a.split("@")[0] if a.split("@")[1] in (OLD, NEW, THEIRS) else a


def text_of(m):
    """Subject, and everything somebody reads in it."""
    import email
    import email.policy
    raw = base64.urlsafe_b64decode(m["raw"] + "===")
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    return msg["Subject"], "".join(p.get_content() for p in msg.walk() if p.get_content_maintype() == "text")


def kept(k):
    """What somebody did in their new account is as they left it."""
    out = []
    for (n, kind, i, *more), want in k.theirs.items():
        if k.new_of(n) not in k.w.accounts or not k.w.licences.get(k.new_of(n)):
            continue
        if kind in ("content", "name", "place", "gone", "open", "shut"):
            d = k.w.new("drive", n)
            t = k.came(n, "file", "folder").get(i)
            f = d.store.get(t)
            there = bool(f) and not d.binned(t)
            if kind == "gone" or (n, "gone", i) in k.theirs or not there:
                got = not there
                want = (n, "gone", i) in k.theirs
            else:
                who = {name_of(p["emailAddress"]): p["role"] for p in d.perms.get(t) or [] if p.get("emailAddress")}
                got = {"content": lambda: d.content.get(t), "name": lambda: f["name"], "place": lambda: (f["parents"] or [None])[0],
                       "open": lambda: who.get(more[0]), "shut": lambda: more[0] not in who}[kind]()
        elif kind == "letter":
            live = [m["labelIds"] for m in k.w.new("gmail", n).messages.values() if text_of(m)[0] == i and "TRASH" not in m["labelIds"]]
            got = "gone" if not live else "archived" if len(live) == 1 and "INBOX" not in live[0] else live
        elif kind == "meeting":
            e = k.w.new("calendar", n).store.get(k.came(n, "event").get(i))
            got = e and e["status"] != "cancelled" and e["summary"] or None
        elif kind == "contact":
            c = k.w.new("people", n).contacts.get(k.came(n, "contact").get(i))
            got = c and c["names"][0]["givenName"]
        elif kind == "task":
            t = next((t for ts in k.w.new("tasks", n).task_store.values() for t in ts if t["id"] == k.came(n, "task").get(i)), {"deleted": True})
            got = {a: t.get(a) for a in want}
        elif kind == "list":
            got = k.came(n, "task_list").get(i) not in k.w.new("tasks", n).lists
        else:
            x, name = k.w.new(i, n), want
            got = {"drive": lambda: [f["name"][:-4] for j, f in x.store.items() if f["name"] == f"{name}.pdf" and not f.get("trashed") and x.content[j] == name.encode()],
                   "gmail": lambda: [text_of(m)[0] for m in x.messages.values() if text_of(m)[0] == name and "INBOX" in m["labelIds"]],
                   "calendar": lambda: [e["summary"] for e in x.store.values() if e["summary"] == name and e["status"] != "cancelled"],
                   "people": lambda: [c["names"][0]["givenName"] for c in x.contacts.values() if c["names"][0]["givenName"] == name],
                   "tasks": lambda: [t["title"] for ts in x.task_store.values() for t in ts if t["title"] == name and not t.get("deleted")]}[i]()
            want = [name]
        if got != want:
            out.append((n, "undone in the new account", kind, i, *more, "they left", want, "now", got))
    return out


def judge(k, followed=True):
    """[what is not as it should be for everybody who can be looked after]. `followed`: the check and its repair have run since."""
    b, w, out = k.b, k.w, []
    there = {n for n in k.taken if k.new_of(n) in w.accounts}
    copies = {}      # an old file: its copies, whoever holds them
    for sid, tid in b.ledger("SELECT source_id, target_id FROM id_mapping WHERE type='file'"):
        copies.setdefault(sid, set()).add(tid)

    def opens(n, what, old, new):
        """A link in what was migrated opens a copy once there is one."""
        for fid in re.findall(r"/file/d/([^/]+)/view", old or ""):
            want = copies.get(fid)
            if want and not any(t in (new or "") for t in want):
                out.append((n, "link", what, fid, sorted(want), (new or "")[:300]))

    for n in sorted(there - k.ended):
        if not w.licences.get(k.new_of(n)):
            continue
        d, new, excused = w.old("drive", n), w.new("drive", n), False
        off = {api for api in ("drive", "gmail", "calendar", "tasks") if k.lacks(n, api)}
        ids = dict(b.ledger("SELECT source_id, target_id FROM id_mapping WHERE type IN ('file','folder') AND source_user=?", d.owner))
        own = {(kind, i) for (m, kind, i, *_) in k.theirs if m == n}      # what they did themselves in the new account is not judged here
        back = {t: s for s, t in ids.items()}
        by_id = lambda kind: {i for a, i in own if a == kind}      # noqa: E731
        for i in k.mine(d) if "drive" not in off else ():
            f, c = d.store[i], new.store.get(ids.get(i))
            if ("gone", i) in own:
                continue
            if not c or c.get("trashed") or new.binned(c["id"]):
                out.append((n, "not there", f["name"]))
                continue
            if c["name"] != f["name"] and ("name", i) not in own:
                out.append((n, "name", f["name"], c["name"]))
            if i in d.content and d.content[i] != new.content.get(c["id"]) and ("content", i) not in own:
                out.append((n, "content", f["name"], d.content[i], new.content.get(c["id"])))
            up = f["parents"][0]
            line = {i, *d.above(i), *(back.get(a) for a in new.above(c["id"]))}      # it, and every folder it lies in on either side
            if c["parents"] != [new.root_id if up == d.root_id else ids.get(up)] and ("place", i) not in own and ("gone", up) not in own:
                out.append((n, "place", f["name"]))
            who = lambda svc, x: {name_of(p["emailAddress"]): p["role"] for p in svc.access(x) if p.get("emailAddress") and p["role"] != "owner"}      # noqa: E731
            want = {a: r for a, r in who(d, i).items() if "@" in a or k.new_of(a) in w.accounts}
            got = {a: r for a, r in who(new, c["id"]).items() if a not in k.gone}
            unsure = {a for a in got.keys() - want.keys() if a not in k.signed - k.ended and "@" not in a}
            excused = excused or bool(unsure)      # their old account may be gone: named by the check, never taken away on a guess
            if want != {a: r for a, r in got.items() if a not in unsure} and not any((x, a) in own for x in ("place", "open", "shut", "gone") for a in line):
                out.append((n, "open to", f["name"], want, got))
            notes = [re.sub(r" ?https://\S+", "", x["content"]) for x in d.comment_store.get(i, [])]
            have = [re.sub(r" ?https://\S+", "", x["content"]) for x in new.comment_store.get(c["id"], [])]
            bare = [re.sub(r"^\[[^\]]*\] ", "", x) for x in have]
            if sorted(bare) != sorted(notes):
                out.append((n, "comments", f["name"], notes, have))
            elif followed:
                for x in d.comment_store.get(i, []):
                    opens(n, f"comment on {f['name']}", x["content"], "\n".join(y["content"] for y in new.comment_store.get(c["id"], [])))
        labels = lambda g: {text_of(m)[0]: sorted({"INBOX", "STARRED"} & set(m["labelIds"])) for m in g.messages.values()      # noqa: E731
                            if "TRASH" not in m["labelIds"]}
        lost = [x for x in k.log if x[0] == "unletter"]
        if "gmail" not in off:
            mine = by_id("letter") | {v for (m, a, *_), v in k.theirs.items() if m == n and a == "own"}
            want, have = ({x: v for x, v in labels(g).items() if x not in mine} for g in (w.old("gmail", n), w.new("gmail", n)))
            if {x: v for x, v in have.items() if x in want or not lost} != want:
                out.append((n, "mail", want, have))
            twice = [x for x, many in Counter(text_of(m)[0] for m in w.new("gmail", n).messages.values() if "TRASH" not in m["labelIds"]).items() if many > 1]
            if twice:
                out.append((n, "mail twice", twice))
            had = {text_of(m)[0]: text_of(m)[1] for m in w.new("gmail", n).messages.values() if "TRASH" not in m["labelIds"]}
            for m in w.old("gmail", n).messages.values():
                subject, body = text_of(m)
                if k.theirs.get((n, "letter", subject)) != "gone":
                    opens(n, f"letter {subject}", body, had.get(subject))
        to, mine = k.came(n, "event"), by_id("meeting")
        skip = {i.split("::")[-1] for i in mine} | {to.get(i) for i in mine}
        meetings = lambda s: sorted(e["summary"] for i, e in s.store.items() if e["status"] != "cancelled" and i not in skip      # noqa: E731
                                    and not e["summary"].startswith("own"))
        cancelled = [x[1][1] for x in k.log if x[0] == "unmeet" and x[1]]
        if "calendar" not in off:
            want, have = meetings(w.old("calendar", n)), [x for x in meetings(w.new("calendar", n)) if x not in cancelled]
            if [x for x in want if x not in cancelled] != have:
                out.append((n, "meetings", want, have, cancelled))
            if followed:
                had = {e["summary"]: e.get("description") for e in w.new("calendar", n).store.values()}
                for e in w.old("calendar", n).store.values():
                    if e["status"] != "cancelled" and e["summary"] not in cancelled and e["id"] not in skip:
                        opens(n, f"meeting {e['summary']}", e.get("description"), had.get(e["summary"]))
        to, mine = k.came(n, "contact"), by_id("contact")
        skip = mine | {to.get(i) for i in mine}
        names = lambda s: sorted(c["names"][0]["givenName"] for i, c in s.contacts.items() if i not in skip      # noqa: E731
                                 and not c["names"][0]["givenName"].startswith("own"))
        left = [x[1][1] for x in k.log if x[0] == "uncontact" and x[1]]
        want, have = names(w.old("people", n)), [x for x in names(w.new("people", n)) if x not in left]
        if [x for x in want if x not in left] != have:
            out.append((n, "contacts", want, have, left))
        if "tasks" not in off:
            to, mine = k.came(n, "task"), by_id("task")
            todo = w.old("tasks", n)
            mine |= {t["id"] for ls in by_id("list") for t in todo.task_store.get(ls, [])}      # what came later into a list they deleted there
            skip = mine | {to.get(i) for i in mine}
            tasks = lambda s: sorted(t["title"] for ts in s.task_store.values() for t in ts if not t.get("deleted") and t["id"] not in skip      # noqa: E731
                                     and not t["title"].startswith("own"))
            left = [x[1][1] for x in k.log if x[0] == "untask" and x[1]] + [t for x in k.log if x[0] == "unlist" and x[1] for t in x[1][2]]
            want, have = tasks(w.old("tasks", n)), [x for x in tasks(w.new("tasks", n)) if x not in left]
            if [x for x in want if x not in left] != have:
                out.append((n, "tasks", want, have, left))
            had = {t["title"]: t.get("notes") for ts in w.new("tasks", n).task_store.values() for t in ts}
            for t in (t for ts in w.old("tasks", n).task_store.values() for t in ts if not t.get("deleted") and t["id"] not in skip):
                opens(n, f"task {t['title']}", t.get("notes"), had.get(t["title"]))
        if followed:
            verdicts = {s: v for s, v in b.ledger("SELECT service, verdict FROM user_verification WHERE source_user=?", d.owner)
                        if v != "IDENTICAL" and s not in off}
            # A meeting cancelled in the old calendar stays in the new one, and is named (decided).
            verdicts = {s: v for s, v in verdicts.items() if (s, v) != ("calendar", "DIFFERENCES") or not cancelled}
            # A file edited in both accounts stays named: a person has to choose.
            left, both = ({i for (i,) in b.ledger(sql, d.owner)} for sql in (
                "SELECT item_id FROM verification_repair_queue WHERE source_user=? AND service='drive' AND resolved_at IS NULL",
                "SELECT item_id FROM audit_log WHERE source_user=? AND item_type='file_edited_twice'"))
            excused = excused or bool(left) and left <= both
            if verdicts and not (excused and verdicts == {"drive": "DIFFERENCES"}):
                out.append((n, "check says", verdicts))
    # The shared drive, as long as somebody who is in it can be asked.
    d, boss = w.old("drive", "ann"), w.new("drive", "admin")
    if any(n in there - k.ended and not k.lacks(n, "drive") for n in ("ann", "ben")):
        ids = dict(b.ledger("SELECT source_id, target_id FROM id_mapping WHERE type='file'"))
        for i, f in d.store.items():
            if i != k.sales and d.drive_of(i) == k.sales and not d.binned(i):
                c = boss.store.get(ids.get(i))
                if not c or c.get("trashed") or c["name"] != f["name"] or boss.content.get(c["id"]) != d.content[i]:
                    out.append(("Sales", f["name"], c and c["name"], c and boss.content.get(c["id"]), d.content[i]))
    return out


def claimed(k):
    """What the check calls somebody's own change is something they did in the new account."""
    out = []
    rows = k.b.ledger("SELECT source_user, service, category, item_id, detail FROM verification_repair_queue WHERE resolution_reason='THEIRS'")
    for user, service, category, item, detail in rows:
        n = name_of(user)
        did = {i for (m, kind, i, *_) in k.theirs if m == n and kind != "own"}
        if service == "drive":
            d, new, ids = k.w.old("drive", n), k.w.new("drive", n), k.came(n, "file", "folder")
            back = {t: s for s, t in ids.items()}
            did = did if {item, *d.above(item), *(back.get(a) for a in new.above(ids.get(item)))} & did else ()
        elif service == "gmail":
            did = {i for i, m in k.w.old("gmail", n).messages.items() if text_of(m)[0] in did}
        elif service == "calendar":
            did = {i.split("::")[-1] for i in did}
        elif service == "tasks" and any(a[0] == n and a[1] in ("task", "list", "own") for a in k.theirs):
            did |= set(k.came(n, "task_list"))      # its order
        if not did or service != "drive" and item not in did:
            out.append(("called theirs", n, service, category, item, detail[:400]))
    return out


def page(k):
    """What the page may not say."""
    b, w, out = k.b, k.w, []
    headline = b.get("status")["headline"]["text"]
    waiting = [n for n in k.taken - k.ended if k.new_of(n) in w.accounts and not w.licences.get(k.new_of(n))
               and not b.ledger("SELECT 1 FROM identity_map WHERE source_email=? AND services_done LIKE '%gmail%'", k.old_of(n))]
    if waiting and headline.startswith(("Everyone", "Everything")):
        out.append(("headline", headline, "without a licence", waiting))
    twice = [f for f, many in Counter(i["fingerprint"] for i in b.incidents()).items() if many > 1]
    if twice:
        out.append(("said twice", twice))
    well = [n for n in k.taken - k.ended if k.new_of(n) in w.accounts and w.licences.get(k.new_of(n))]
    lacks = sorted((n, api) for n in well for api in ("drive", "gmail", "calendar", "tasks") if k.lacks(n, api))
    told = [t for t in b.needs_you() if t.endswith(("in the old Workspace", "in the old Workspace any more"))]
    if bool(lacks) != bool(told) and not [n for n in k.taken if n not in well]:
        out.append(("needs you", told, lacks))
    return out


def unsettled(k):
    """Once everything is over, nothing may still be called failed for those who can be looked after."""
    well = {k.old_of(n) for n in k.taken - k.ended if k.new_of(n) in k.w.accounts and k.w.licences.get(k.new_of(n))
            and not any(k.lacks(n, api) for api in ("drive", "gmail", "calendar", "tasks"))} | {"groups"}
    if not k.w.off:
        well.add("__shared_drives__")
    return [("still failed", *r) for r in k.b.ledger("SELECT source_user, item_type, item_id, status, substr(error_message, 1, 200), timestamp "
                                                     "FROM audit_log WHERE status LIKE 'FAILED%'") if r[0] in well]


def records(k):
    """Everything that would explain it."""
    b, out = k.b, []
    out += [("people", *r) for r in b.ledger("SELECT source_email, entity_type, status, services_done, substr(notes, 1, 400) FROM identity_map")]
    out += [("failed", *r) for r in b.ledger("SELECT source_user, item_type, item_id, status, substr(error_message, 1, 300), timestamp FROM audit_log WHERE status LIKE 'FAILED%'")]
    for r in b.ledger("SELECT source_user, service, verdict, verified_at, payload FROM user_verification WHERE verdict<>'IDENTICAL'"):
        said = json.loads(r[4] or "{}")
        out.append(("check", *r[:4], [c for c in said.get("checks") or () if c["status"] not in ("MATCHED", "EMPTY", "NOT_SELECTED")],
                    {a: v for a, v in said.items() if v and a not in ("checks", "coverage", "provenance")}))
    out += [("queue", *r) for r in b.ledger("SELECT source_user, service, category, issue, state, substr(detail, 1, 300) FROM verification_repair_queue WHERE state<>'RESOLVED'")]
    out += [("incident", i["kind"], i["title"], i["summary"][:600]) for i in b.incidents()]
    return "\n".join(str(x)[:1800] for x in out)


def tracebacks():
    out = []
    for j in Job.all:
        if isinstance(j.log, str) and os.path.exists(j.log):
            text = open(j.log).read()
            if "Traceback" in text and "enough avail" not in text:      # without a licence nothing opens: said, and tried again
                out.append((j.name, text[text.index("Traceback"):][:1500]))
    return out


@pytest.mark.parametrize("seed", SEEDS)
def test_weeks(seed, started):  # noqa: F811
    rnd = random.Random(seed)
    k = Weeks(started, rnd)
    k.b.every_half_hour()

    def half_hour(last=False):
        for a in k.w.accounts if k.all_in else ():
            if a.endswith((NEW, THEIRS)):
                k.w.accounts[a]["lastLoginTime"] = (datetime.now(timezone.utc) + timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        before = len(jobs())
        k.b.catch_up()
        k.log.append(("   catch-up", jobs()[before:]))

    def look(day, followed=True):
        k.log.append(("   needs you", k.b.needs_you()))
        k.log.append(("   headline", k.b.get("status")["headline"]["text"]))
        k.log.append(("   state", {"signed": sorted(k.signed), "ended": sorted(k.ended), "taken": sorted(k.taken), "gone": sorted(k.gone),
                                   "off": sorted(k.w.off), "licences": {a.split("@")[0]: bool(s) for a, s in k.w.licences.items()}}))
        wrong = kept(k) + judge(k, followed) + unsettled(k) + page(k) + claimed(k)
        bad = [j for j in jobs() if j[1] not in (0, None) and not (j == ("delta", 2))]
        story = "\n".join(map(str, k.log)) + "\n\nRECORDS\n" + records(k)
        assert not wrong, "\n".join(map(str, wrong)) + "\n\n" + story
        assert k.out or not bad and not tracebacks(), str(bad) + str(tracebacks()) + "\n\n" + story
        stale = [(i["kind"], i["title"], i["summary"][:400]) for i in k.b.incidents() if i["kind"] not in ("watch_signins", "parity_gate", "domain_rename")
                 and not (i["title"].startswith("A catch-up could not start") and not k.signed - k.ended)]
        assert not stale, "\n".join(map(str, stale)) + "\n\n" + story
        assert k.w.outside == [] and not [o for o in k.w.odd if o.startswith("source")], (k.w.outside, k.w.odd, story)

    for day in range(rnd.randint(2, 4)):
        k.log.append(("-- day", day))
        k.work(rnd.randint(2, 7))
        k.w.seats = 50 if rnd.random() < .7 else k.w.seats
        for n in range(3 if k.out else 2):
            if n == 2:
                for d in k.w.held._svcs.values():      # it is over
                    d._faults.clear()
                k.fuse = None
            half_hour()
        look(day)
    if rnd.random() < .35 and k.signed - k.ended:      # the domain changes over
        k.log.append(("-- the switch", ""))
        k.w.off.clear()
        for n in sorted(k.gone):
            k.w.accounts[at(n, NEW)] = k.gone[n]
        k.gone.clear()
        for n in k.taken:
            k.w.licences[at(n, NEW)] = STARTER
        half_hour()
        half_hour()
        k.log.append(("   said before", k.b.switch_list(check=True)["signins"]["detail"]))
        they_move(k.w, *ALL)
        k.w.lets_go(OLD)
        for op in rnd.sample(["letter", "file", "edit", "contact", "task", "rename", "share"], 4):
            k.log.append((op, getattr(k, op)()))
        for _ in range(2):
            k.b.look()
        k.log.append(("   given", given(k.b).get("detail")))
        for _ in range(2):
            k.b.look()
        k.log.append(("   after", jobs()[-4:]))
        look("switch", followed=False)
