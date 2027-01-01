"""Random work in a migrated account's mail, calendars, contacts and to-do lists, judged after every catch-up (lessons 235 to
242), as test_drive_histories does for Drive: what changes in the old account arrives, and what somebody did in the new one
holds. And what the one-to-one check says of a copy that was changed (lesson 265).
HISTORIES=500 plays more than the suite does, HISTORY=17 that one alone; a failure prints who did what."""
import base64
import copy
import io
import json
import os
import random
import sqlite3
import urllib.request

import pytest

import known_issues
import verification_repairs
import verify_sample
from calendar_engine import CalendarMigrator, list_settings
from contacts_engine import ContactsMigrator
from db import bulk_seed_identities
from gmail_engine import GmailMigrator, label_shown
from tasks_engine import TasksMigrator, orders
from tests.conftest import SRC_USER, TGT_USER

BOB, EVE, ZOE = "bob@tenanta.com", "eve@tenanta.com", "zoe@tenantb.com"
NEW = {p: p.replace("tenanta", "tenantb") for p in (SRC_USER, BOB, EVE)}
STAR = "contactGroups/starred"
LATE = "2099-01-01T00:00:00Z"      # an edit in the new account: after anything Bitport wrote
SEEDS = [int(os.environ["HISTORY"])] if os.getenv("HISTORY") else range(int(os.getenv("HISTORIES", "12")))


class Someone:
    """Every op changes one thing. In the old account it returns what; in the new one (the old ids it concerns, a key,
    whether it still is as they made it)."""
    def __init__(self, svc, rnd, src=None, db=None):
        self.s, self.r, self.src, self.db, self.n, self.t, self.log = svc, rnd, src, db, 0, 0, []

    def now(self):
        self.t += 1
        return f"2026-12-{1 + self.t // 1440:02d}T{self.t // 60 % 24:02d}:{self.t % 60:02d}:00Z"

    def name(self, kind):
        self.n += 1
        return f"{'own-' if self.db else ''}{kind}{self.n}"

    def pick(self, choices):
        choices = list(choices)
        return self.r.choice(choices) if choices else None

    def play(self, *ops):
        op = self.r.choice(ops)
        did = getattr(self, op)()
        self.log.append((op, did[1] if self.db and did else did))
        return op, did

    def old(self, kind):
        """The old id of every copy."""
        return {t: s for s, t in self.db.mapped_ids(SRC_USER, (kind,)).items()}

    @staticmethod
    def until(agreed, holds):
        """Theirs up to the day the old account says the same: from then on it leads again, and rightly so."""
        seen = []
        return lambda: seen.append(agreed()) or any(seen) or holds()


# -- mail ---------------------------------------------------------------------
class OldMail(Someone):
    FIRST = ["message"] * 6 + "label label draft filter signature reply_on delegate".split()
    OPS = ("message label draft filter signature reply_on delegate read star archive tag untag bin unbin not_spam rename_label "
           "colour_label hide_label edit_draft send_draft drop_filter reply_off language undelegate forward forward_off imap delete").split()

    def _raw(self, by=BOB):
        i = self.name("m")
        return (f"Message-ID: <{i}@tenanta.com>\r\nFrom: {by}\r\nTo: {SRC_USER}\r\nSubject: {i}\r\n"
                f"Date: Mon, 1 Dec 2026 10:00:00 +0000\r\n\r\nbody {i}\r\n").encode()

    def _label(self):
        return self.pick(l for l in self.s.labels if l["type"] == "user")

    def _mail(self, *having, binned=False):
        return self.pick(i for i, m in self.s.messages.items()
                         if set(having) <= set(m["labelIds"]) and ("TRASH" in m["labelIds"]) == binned)

    def _relabel(self, m, add=(), remove=()):
        if m:
            has = self.s.messages[m]["labelIds"]
            self.s.relabel(m, add=tuple(l for l in add if l not in has), remove=tuple(l for l in remove if l in has))
        return m

    def _switch(self, label):
        m = self._mail()
        return self._relabel(m, remove=(label,)) if m and label in self.s.messages[m]["labelIds"] else self._relabel(m, (label,))

    def message(self):
        labels = {"ARCHIVE": []}.get(kind := self.r.choice(["INBOX", "INBOX", "SENT", "SPAM", "ARCHIVE"]), [kind])
        labels += ["UNREAD"] if kind == "INBOX" and self.r.random() < .6 else []
        labels += [l["id"]] if (l := self._label()) and self.r.random() < .5 else []
        return self.s.add_message(self._raw(), labels)

    read = lambda self: self._switch("UNREAD")
    star = lambda self: self._switch("STARRED")
    archive = lambda self: self._relabel(self._mail("INBOX"), remove=("INBOX",))
    bin = lambda self: self._relabel(self._mail(), ("TRASH",), ("INBOX",))
    unbin = lambda self: self._relabel(self._mail(binned=True), ("INBOX",), ("TRASH",))
    not_spam = lambda self: self._relabel(self._mail("SPAM"), ("INBOX",), ("SPAM",))
    delete = lambda self: (m := self._mail(binned=True)) and self.s.messages.pop(m) and m
    tag = lambda self: (l := self._label()) and self._relabel(self._mail(), (l["id"],))
    untag = lambda self: (l := self._label()) and self._relabel(self._mail(l["id"]), remove=(l["id"],))
    label = lambda self: self.s.add_user_label(self.name("label"), self.pick([None, {"backgroundColor": "#000000"}]))

    def rename_label(self):
        if l := self._label():
            l["name"] = self.name("renamed")
            return l["id"]

    def colour_label(self):
        if l := self._label():
            l["color"] = {"backgroundColor": self.name("#"), "textColor": "#ffffff"}
            return l["id"]

    def hide_label(self):
        if l := self._label():
            l["labelListVisibility"] = self.pick(v for v in ("labelHide", "labelShowIfUnread", "labelShow") if v != l.get("labelListVisibility"))
            return l["id"]

    draft = lambda self: self.s.add_draft(self._raw(SRC_USER))

    def edit_draft(self):
        if d := self.pick(self.s.drafts):
            self.s.edit_draft(d, self._raw(SRC_USER))
            return d

    def send_draft(self):
        if d := self.pick(self.s.drafts):
            return self.s.add_message(base64.urlsafe_b64decode(self.s.drafts.pop(d)["message"]["raw"]), ["SENT"])

    def filter(self):
        l = self._label() if self.r.random() < .5 else None
        return self.s.add_filter({"from": self.name("sender")}, {"addLabelIds": [l["id"]]} if l else {"removeLabelIds": ["INBOX"]})

    def drop_filter(self):      # Gmail's own edit of one is this and a new one
        if f := self.pick(self.s.filters):
            self.s.filters.remove(f)
            return f["id"]

    signature = lambda self: self.s.set_signature(self.name("<b>sig") + "</b>")

    def reply_on(self):
        self.s.vacation_settings = {"enableAutoReply": True, "responseSubject": self.name("away"), "responseBodyHtml": "back soon"}

    def reply_off(self):
        self.s.vacation_settings = {**self.s.vacation_settings, "enableAutoReply": False}

    def language(self):
        self.s.language_settings = {"displayLanguage": self.r.choice(["en", "ne", "hi", "fr"])}

    def imap(self):
        self.s.imap_settings = {"enabled": self.r.random() < .5}

    def delegate(self):
        who = self.r.choice([BOB, EVE])
        if {"delegateEmail": who} not in self.s.mailbox_delegates:
            self.s.mailbox_delegates.append({"delegateEmail": who})
            return who

    def undelegate(self):
        if d := self.pick(self.s.mailbox_delegates):
            self.s.mailbox_delegates.remove(d)
            return d["delegateEmail"]

    def forward(self):
        who = self.r.choice([BOB, EVE])
        if who not in [a["forwardingEmail"] for a in self.s.forwarding_addresses]:
            self.s.forwarding_addresses.append({"forwardingEmail": who})
        self.s.auto_forwarding = {"enabled": True, "emailAddress": who, "disposition": "leaveInInbox"}
        return who

    def forward_off(self):
        self.s.auto_forwarding = {"enabled": False}


class NewMail(Someone):
    OPS = "rename_label colour_label delete_label undelegate let_in drop_filter filter".split()

    def _look(self, key, value):
        ids = {t: s for s, t in self.db.get_label_map(SRC_USER).items()}
        if l := self.pick(l for l in self.s.labels if l["id"] in ids):
            l[key] = value
            now = lambda: next((x for x in self.s.labels if x["id"] == l["id"]), None)
            return {ids[l["id"]]}, (key, l["id"]), lambda: not now() or now()[key] == value

    rename_label = lambda self: self._look("name", self.name("label"))
    colour_label = lambda self: self._look("color", {"backgroundColor": self.name("#")})

    def delete_label(self):
        ids = {t: s for s, t in self.db.get_label_map(SRC_USER).items()}
        if l := self.pick(l for l in self.s.labels if l["id"] in ids):
            self.s.labels.remove(l)
            for f in self.s.filters:
                f["action"]["addLabelIds"] = [i for i in f["action"].get("addLabelIds", []) if i != l["id"]]
            names = {l["name"], next((x["name"] for x in self.src.labels if x["id"] == ids[l["id"]]), None)}
            return {ids[l["id"]]}, ("label gone", l["id"]), lambda: not any(x["name"] in names for x in self.s.labels)

    def undelegate(self):
        if d := self.pick(self.s.mailbox_delegates):
            self.s.mailbox_delegates.remove(d)
            return {d["delegateEmail"]}, ("delegate", d["delegateEmail"]), lambda: True      # let in again there: here too

    def let_in(self):
        if {"delegateEmail": ZOE} not in self.s.mailbox_delegates:
            self.s.mailbox_delegates.append({"delegateEmail": ZOE})
        return {ZOE}, ("delegate", ZOE), lambda: {"delegateEmail": ZOE} in self.s.mailbox_delegates

    def drop_filter(self):
        if f := self.pick(self.s.filters):
            self.s.filters.remove(f)
            who = f["criteria"]["from"]
            return {who}, ("filter", who), lambda: who not in [x["criteria"]["from"] for x in self.s.filters]

    def filter(self):
        i = self.s.add_filter({"from": (who := self.name("sender"))}, {"removeLabelIds": ["INBOX"]})
        return {who}, ("filter", who), lambda: i in [x["id"] for x in self.s.filters]

    def excuses(self, kind, item, was, now, theirs):      # what an email or a draft carries, and one setting of each kind: the old side's
        return item in theirs or kind in ("message labels", "draft")


def judge_mail(src, tgt, db):
    a, b = ({l["id"]: l for l in svc.labels} for svc in (src, tgt))
    copy = db.get_label_map(SRC_USER)
    name = lambda labels, i: labels[i]["name"] if i in labels else i
    made = set(db.mapped_ids(SRC_USER, ("message", "draft")).values()) | set(copy.values())
    yield "mail nobody made", "", [], [i for i in (*tgt.messages, *tgt.drafts, *(i for i, l in b.items() if l["type"] == "user")) if i not in made]
    for i, m in src.messages.items():
        there = tgt.messages.get(db.get_target_id(SRC_USER, i, "message"))
        if "TRASH" not in m["labelIds"]:
            yield "message labels", i, {name(a, l) for l in m["labelIds"]}, there and {name(b, l) for l in there["labelIds"]}
    for i, l in a.items():
        if l["type"] == "user":
            there = b.get(copy.get(i), {})
            yield "label name", i, l["name"], there.get("name")
            yield "label colour", i, l.get("color"), there.get("color")
            yield "label shown", i, label_shown(l), label_shown(there)
    for i, d in src.drafts.items():
        there = tgt.drafts.get(db.get_target_id(SRC_USER, i, "draft"))
        said = lambda draft: base64.urlsafe_b64decode(draft["message"]["raw"]).partition(b"\r\nTo: ")[2]      # below its From, which Gmail writes
        yield "draft", i, said(d), there and said(there)
    rules = lambda svc, labels: {f["criteria"]["from"]: {name(labels, i) for ids in f["action"].values() for i in ids} for f in svc.filters}
    # One that only puts on a label the person deleted has nothing left to do there.
    idle = {f["criteria"]["from"] for f in src.filters if f["action"].get("addLabelIds") and copy.get(f["action"]["addLabelIds"][0]) not in b}
    x, y = rules(src, a), rules(tgt, b)
    for who in x.keys() | y.keys():
        yield "filter", who, who in x and who not in idle or None, who in y and who not in idle or None
    who = lambda svc: {d["delegateEmail"] for d in svc.mailbox_delegates}
    for p in {NEW[d] for d in who(src)} | who(tgt):
        yield "delegate", p, p in {NEW[d] for d in who(src)}, p in who(tgt)
    away = lambda v: v.get("enableAutoReply") and v["responseSubject"]
    to = lambda f: f.get("enabled") and NEW.get(f["emailAddress"], f["emailAddress"])
    yield "signature", "", src.signature_for(), tgt.signature_for()
    yield "auto-reply", "", away(src.vacation_settings) or None, away(tgt.vacation_settings) or None
    yield "forwarding", "", to(src.auto_forwarding) or None, to(tgt.auto_forwarding) or None
    for k in ("language_settings", "imap_settings"):
        yield k, "", getattr(src, k), getattr(tgt, k) if getattr(src, k) else {}


# -- calendars ----------------------------------------------------------------
MAY = {"guestsCanModify": False, "guestsCanInviteOthers": True, "guestsCanSeeOtherGuests": True}


class OldCalendar(Someone):
    FIRST = ["event"] * 6 + "calendar calendar share event_on event_on series".split()
    OPS = ("event calendar share event_on series change_day change_day one_day rename retime about no_about guests answer cancel colour "
           "switch switch edit_on rename_calendar describe_calendar dress_calendar share_primary unshare change_role allow remind").split()

    def __init__(self, *a):
        super().__init__(*a)
        self.s.acls["primary"].append({"id": "owner", "scope": {"type": "user", "value": SRC_USER}, "role": "owner"})

    def _new(self, **more):
        return self.s.add_event(self.name("event"), ical=self.name("i") + "@tenanta.com", updated=self.now(), **more)

    event = lambda self: self._new()
    series = lambda self: self._new(recurrence=["RRULE:FREQ=WEEKLY"])

    def one_day(self):
        """They are invited to one day of a colleague's series; the series itself is not in their calendar."""
        day = f"2027-03-{self.r.randint(1, 28):02d}"
        i = f"theirs_{day.replace('-', '')}T090000Z"
        return None if i in self.s.store else self.s.add_event(
            self.name("one-day"), ical="theirs@tenanta.com", organizer=BOB, recurring_event_id="theirs",
            original_start=day + "T09:00:00Z", event_id=i, updated=self.now())

    def _edit(self, _event=None, **kw):
        if e := _event or self.pick(i for i, e in self.s.store.items() if e["status"] != "cancelled"):
            self.s.edit_event(e, updated=self.now(), **kw)
            return e

    rename = lambda self: self._edit(summary=self.name("renamed"))
    about = lambda self: self._edit(description=self.name("about"), location=self.name("room"))
    no_about = lambda self: self._edit(description="", location="")
    colour = lambda self: self._edit(colorId=str(self.r.randint(1, 11)))

    def retime(self):
        day = f"2027-01-{self.r.randint(1, 28):02d}"
        return self._edit(start={"dateTime": day + "T09:00:00Z"}, end={"dateTime": day + "T10:00:00Z"})

    remind = lambda self: self._edit(reminders=self.pick([{"useDefault": True}, {"useDefault": False}, {
        "useDefault": False, "overrides": [{"method": "popup", "minutes": self.r.randint(1, 60)}]}]))

    def allow(self):
        """What its guests may do: Google names only what is not as usual."""
        if e := self.pick(i for i, x in self.s.store.items() if x["status"] != "cancelled"):
            k, usual = self.pick(MAY.items())
            if self.s.store[e].get(k, usual) != usual:
                del self.s.store[e][k]
                return self._edit(e)
            return self._edit(e, **{k: not usual})

    def guests(self):
        who = self.r.sample([BOB, EVE, "x@customer.com", "y@customer.com"], self.r.randint(0, 3))
        return self._edit(attendees=[{"email": w, "responseStatus": "needsAction"} for w in who])

    def answer(self):
        if e := self.pick(i for i, e in self.s.store.items() if e.get("attendees") and e["status"] != "cancelled"):
            rows = [dict(a) for a in self.s.store[e]["attendees"]]
            self.r.choice(rows)["responseStatus"] = self.r.choice(["accepted", "declined", "tentative"])
            return self._edit(e, attendees=rows)

    def change_day(self):
        """One day of a series, put at another time or cancelled."""
        cals = ("primary", *self.s.calendar_store)
        if at := self.pick((c, i) for c in cals for i, x in self.s._events_of(c).items() if x.get("recurrence") and x["status"] != "cancelled"):
            (c, e), day, hour = at, f"2027-02-{self.r.randint(1, 28):02d}", self.r.randint(10, 18)
            rows = self.s._events_of(c)
            i = f"{e}_{day.replace('-', '')}T090000Z"
            rows[i] = {**{k: v for k, v in rows[e].items() if k != "recurrence"}, "id": i, "recurringEventId": e, "updated": self.now(),
                       "originalStartTime": {"dateTime": day + "T09:00:00Z"}, "status": self.pick(["confirmed", "confirmed", "cancelled"]),
                       "start": {"dateTime": f"{day}T{hour}:00:00Z"}, "end": {"dateTime": f"{day}T{hour}:30:00Z"}}
            return i

    def cancel(self):
        if e := self._edit():
            for i, x in self.s.store.items():      # a series with its changed days
                if e in (i, x.get("recurringEventId")):
                    x.update(status="cancelled", updated=self.s.store[e]["updated"])
            return e

    def switch(self):
        """The person picks another calendar for an event; a series goes with its changed days."""
        cals = ("primary", *self.s.calendar_store)
        frm, e = self.pick((c, i) for c in cals for i, x in self.s._events_of(c).items()
                           if x["status"] != "cancelled" and not x.get("recurringEventId"))
        to, when = self.pick(c for c in cals if c != frm), self.now()
        for i, x in list(self.s._events_of(frm).items()):
            if e in (i, x.get("recurringEventId")):
                self.s._events_of(to)[i] = {**x, "updated": when}
                x.update(status="cancelled", updated=when)
        return e

    calendar = lambda self: self.s.add_calendar(self.name("calendar"))

    def _look(self, **kw):
        c = self.pick(self.s.calendar_store)
        self.s.calendar_store[c].update(kw)
        return c

    rename_calendar = lambda self: self._look(summary=self.name("renamed"))
    describe_calendar = lambda self: self._look(description=self.name("about"))

    def dress_calendar(self):
        """What each person sets for themselves: a calendar's colour, a name of their own, whether it is listed and shown."""
        c = self.pick([self.s.owner, *self.s.calendar_store])
        look = self.s.list_settings.setdefault(c, {})
        look.update(self.pick([{"backgroundColor": self.name("#")}, {"summaryOverride": self.name("my")}, {"summaryOverride": None},
                               {"hidden": not look.get("hidden")}, {"selected": not look.get("selected", True)}]))
        return c

    def event_on(self):
        c = self.pick(self.s.calendar_store)
        e = self.s.add_event_to(c, self.name("event"), ical=self.name("i") + "@tenanta.com")
        self.s.cal_events[c][e]["updated"] = self.now()
        return e

    def edit_on(self):
        c = self.pick(self.s.calendar_store)
        if e := self.pick(self.s.cal_events[c]):
            self.s.edit_event(e, cal=c, updated=self.now(), summary=self.name("renamed"))
            return e

    def share(self, cal=None):
        c, who = cal or self.pick(self.s.calendar_store), self.r.choice([BOB, EVE, "x@customer.com", None])
        scope = {"type": "user", "value": who} if who else {"type": "default"}
        if scope not in [r["scope"] for r in self.s.acls[c]]:
            role = self.r.choice(["reader", "freeBusyReader"] + ["writer", "owner"] * bool(who))
            self.s.acls[c].append({"id": self.name("rule"), "scope": scope, "role": role})
            return f"{c}/{who}"

    share_primary = lambda self: self.share("primary")

    def _rule(self):
        return self.pick((c, r) for c, rows in self.s.acls.items() for r in rows if r["scope"].get("value") != SRC_USER) or (None, None)

    def unshare(self):
        c, r = self._rule()
        if r:
            self.s.acls[c].remove(r)
            return f"{c}/{r['scope'].get('value')}"

    def change_role(self):
        c, r = self._rule()
        if r:
            r["role"] = self.pick(x for x in ("reader", "freeBusyReader") if x != r["role"])
            return f"{c}/{r['scope'].get('value')}"


class NewCalendar(Someone):
    OPS = "rename describe delete unshare change_role share".split()

    def _look(self, key):
        ids = self.old("calendar")
        if c := self.pick(c for c in self.s.calendar_store if c in ids):
            value = self.s.calendar_store[c][key] = self.name(key)
            return {ids[c]}, (key, c), lambda: c not in self.s.calendar_store or self.s.calendar_store[c][key] == value

    rename = lambda self: self._look("summary")
    describe = lambda self: self._look("description")

    def delete(self):
        ids = self.old("calendar")
        if c := self.pick(c for c in self.s.calendar_store if c in ids):
            self.s.calendar_store.pop(c)
            return {("gone", x) for x in (ids[c], *self.src._events_of(ids[c]))}, ("gone", c), lambda: (
                c not in self.s.calendar_store and self.db.get_target_id(SRC_USER, ids[c], "calendar") == c)

    def _rule(self):
        ids = {**self.old("calendar"), "primary": "primary"}
        c, r = self.pick((c, r) for c in ("primary", *self.s.calendar_store) if c in ids
                         for r in self.s.acls[c] if r["role"] != "owner") or (None, None)
        return c, r, c and f"{ids[c]}/{r['scope'].get('value', '')}"

    def unshare(self):
        c, r, key = self._rule()
        if r:
            self.s.acls[c].remove(r)
            return {key}, ("share", key), lambda: True      # shared again there: here too

    def change_role(self):      # to one the old account never gives here
        c, r, key = self._rule()
        if r:
            role = r["role"] = "writerWithoutPrivateAccess"
            return {key}, ("share", key), lambda: role in [x["role"] for x in self.s.acls[c] if x["scope"] == r["scope"]]

    def share(self):
        ids, scope = {**self.old("calendar"), "primary": "primary"}, {"type": "user", "value": ZOE}
        c = self.pick(c for c in ("primary", *self.s.calendar_store) if c in ids and scope not in [r["scope"] for r in self.s.acls[c]])
        if c:
            self.s.acls[c].append({"id": self.name("rule"), "scope": scope, "role": "reader"})
            return {f"{ids[c]}/{ZOE}"}, ("share", f"{ids[c]}/{ZOE}"), lambda: scope in [r["scope"] for r in self.s.acls[c]]

    def excuses(self, kind, item, was, now, theirs):
        if kind == "calendar look" and now:      # what they switch off in the old list is not told to one they work in here
            return {k for k in {*was, *now} if was.get(k) != now.get(k)} <= {"summaryOverride", "hidden", "selected"} - was.keys()
        return item in theirs or any(("gone", part) in theirs for part in item.split("/"))


def judge_calendar(src, tgt, db):
    copy = {"primary": "primary", **db.mapped_ids(SRC_USER, ("calendar",))}
    live = [e["iCalUID"] for c in ("primary", *tgt.calendar_store) for e in tgt._events_of(c).values()
            if e["status"] != "cancelled" and not e.get("recurringEventId")]
    yield "calendars nobody made", "", [], [c for c, v in tgt.calendar_store.items() if c not in copy.values()]
    answers = lambda e, tr=lambda x: x: {tr(a["email"]): a["responseStatus"] for a in e.get("attendees") or []}
    look = lambda side, c: list_settings(side.calendarList()._get(c))[0] if c in (side.owner, *side.calendar_store) else {}
    yield "calendar look", "primary", look(src, SRC_USER), look(tgt, TGT_USER)
    for c, about in src.calendar_store.items():
        there = tgt.calendar_store.get(copy.get(c), {})
        for k in ("summary", "description", "timeZone"):
            yield f"calendar {k}", c, about.get(k) or "", there.get(k) or ""
        yield "calendar look", c, look(src, c), look(tgt, copy.get(c, ""))
    for c in ("primary", *src.calendar_store):
        for i, e in src._events_of(c).items():
            there = tgt._events_of(copy.get(c)).get(db.get_target_id(SRC_USER, f"{c}::{i}", "event"))
            series = src._events_of(c).get(e.get("recurringEventId"))
            if (series or e)["status"] == "cancelled":      # a whole event cancelled after it was migrated stays, for a person to decide
                continue
            if e["status"] == "cancelled":      # one day of it is an edit
                day = f"{db.get_target_id(SRC_USER, f'{c}::' + series['id'], 'event')}{i.removeprefix(series['id'])}"
                yield "event day", f"{c}/{i}", "cancelled", tgt._events_of(copy.get(c)).get(day, {}).get("status")
                continue
            if not series:
                yield "event copies", f"{c}/{i}", 1, live.count(f"{i}@google.com" if e.get("recurringEventId") else e["iCalUID"])
            for k in ("summary", "description", "location", "start", "end", "colorId", "recurrence", "status"):
                yield f"event {k}", f"{c}/{i}", e.get(k) or "", there and (there.get(k) or "")
            for k, usual in {**MAY, "reminders": {"useDefault": True}}.items():
                yield f"event {k}", f"{c}/{i}", e.get(k, usual), there and there.get(k, usual)
            x, y = ({}, {}) if series else (answers(e, lambda w: NEW.get(w, w)), answers(there or {}))      # one day keeps its series' guests
            y.pop(copy.get(c), None)
            for w in x.keys() | y.keys():      # an answer given only on the copy is kept
                yield "event guests", f"{c}/{i}/{w}", x.get(w), x.get(w) if x.get(w) == "needsAction" and w in y else y.get(w)
        rules = lambda svc, cal, me, tr=lambda x: x: {tr(r["scope"].get("value", "")): r["role"] for r in svc.acls[cal] if r["scope"].get("value") != me}
        x, y = rules(src, c, SRC_USER, lambda w: NEW.get(w, w)), rules(tgt, copy.get(c), TGT_USER)
        for w in x.keys() | y.keys():
            yield "calendar share", f"{c}/{w}", x.get(w), y.get(w)


# -- contacts -----------------------------------------------------------------
class OldContacts(Someone):
    FIRST = ["contact"] * 5 + "group group join join".split()
    OPS = "contact group join leave rename phone no_phone note date star unstar photo no_photo rename_group delete delete_group".split()

    def _edit(self, r=None, **kw):
        r = r or self.pick(self.s.contacts)
        self.s.contacts[r].update(kw, metadata={"sources": [{"type": "CONTACT", "updateTime": self.now()}]})
        return r

    contact = lambda self: self._edit(self.s.add_contact(n := self.name("person"), f"{n}@customer.com"))
    rename = lambda self: self._edit(names=[{"givenName": (n := self.name("renamed")), "displayName": n}])
    phone = lambda self: self._edit(phoneNumbers=[{"value": self.name("98")}])
    no_phone = lambda self: self._edit(phoneNumbers=[])
    note = lambda self: self._edit(biographies=[{"value": self.name("note")}])
    date = lambda self: self._edit(events=[{"type": "anniversary", "date": {"month": 5, "day": self.r.randint(1, 28)}}])
    photo = lambda self: self._edit(photos=[{"url": "https://photos.example/" + self.name("photo")}])
    no_photo = lambda self: self._edit(photos=[])
    group = lambda self: self.s.add_group(self.name("group"))

    def _member(self, on, g=None):
        r, g = self.pick(self.s.contacts), g or self.pick(self.s.groups)
        if not g:
            return None
        rest = [m for m in self.s.contacts[r]["memberships"] if m["contactGroupMembership"]["contactGroupResourceName"] != g]
        return self._edit(r, memberships=rest + [{"contactGroupMembership": {"contactGroupResourceName": g}}] * on)

    join = lambda self: self._member(True)
    leave = lambda self: self._member(False)
    star = lambda self: self._member(True, STAR)
    unstar = lambda self: self._member(False, STAR)

    def rename_group(self):
        if g := self.pick(self.s.groups):
            self.s.groups[g]["name"] = self.name("renamed")
            return g

    def delete(self):
        return len(self.s.contacts) > 3 and self.s.contacts.pop(r := self.pick(self.s.contacts)) and r

    def delete_group(self):
        if g := self.pick(self.s.groups):
            for c in self.s.contacts.values():
                c["memberships"] = [m for m in c["memberships"] if m["contactGroupMembership"]["contactGroupResourceName"] != g]
            return self.s.groups.pop(g) and g


class NewContacts(Someone):
    OPS = "edit delete join leave star rename_group delete_group contact".split()

    def _pick(self):
        ids = self.old("contact")
        c = self.pick(c for c in self.s.contacts if c in ids)
        return c, ids.get(c)

    def edit(self):
        c, r = self._pick()
        if c:
            n = self.name("person")
            self.s.contacts[c].update(names=[{"givenName": n, "displayName": n}], metadata={"sources": [{"type": "CONTACT", "updateTime": LATE}]})
            return {r}, ("name", c), lambda: c not in self.s.contacts or self.s.contacts[c]["names"][0]["givenName"] == n

    def delete(self):
        c, r = self._pick()
        if c:
            mail = self.s.contacts[c]["emailAddresses"]
            self.s.people().deleteContact(resourceName=c).execute()
            return {r}, ("gone", c), lambda: mail not in [x.get("emailAddresses") for x in self.s.contacts.values()]

    def _member(self, on, g=None):
        (c, r), ids = self._pick(), self.old("contact_group")
        g = g or self.pick(x for x in self.s.groups if x in ids)
        if c and g and (c in self.s.group_members[g]) != on:
            self.s.contactGroups().modify(resourceName=g, body={"resourceNamesToAdd" if on else "resourceNamesToRemove": [c]}).execute()
            there = lambda: ids.get(g, g) in [m["contactGroupMembership"]["contactGroupResourceName"]
                                              for m in self.src.contacts.get(r, {}).get("memberships", [])]
            return {(r, g)}, ("in", c, g), self.until(lambda: there() == on, lambda: c not in self.s.contacts or (
                g not in self.s.groups and g != STAR) or (c in self.s.group_members[g]) == on)

    join = lambda self: self._member(True)
    leave = lambda self: self._member(False)
    star = lambda self: self._member(self.r.random() < .5, STAR)

    def rename_group(self):
        ids = self.old("contact_group")
        if g := self.pick(g for g in self.s.groups if g in ids):
            n = self.s.groups[g]["name"] = self.name("group")
            return {ids[g]}, ("group", g), lambda: g not in self.s.groups or self.s.groups[g]["name"] == n

    def delete_group(self):
        ids = self.old("contact_group")
        if g := self.pick(g for g in self.s.groups if g in ids):
            for c in list(self.s.group_members[g]):
                self.s.contactGroups().modify(resourceName=g, body={"resourceNamesToRemove": [c]}).execute()
            self.s.groups.pop(g)
            return {ids[g], ("group", g)}, ("group gone", g), lambda: (
                g not in self.s.groups and self.db.get_target_id(SRC_USER, ids[g], "contact_group") in (g, None))

    def contact(self):
        c = self.s.add_contact(self.name("mine"))
        return set(), ("own", c), lambda: c in self.s.contacts

    def excuses(self, kind, item, was, now, theirs):
        if kind == "contact labels" and isinstance(now, set):      # only the ones they did something about, on this contact or at all
            return all((item, g) in theirs or ("group", g) in theirs for g in was ^ now)
        return item in theirs


def judge_contacts(src, tgt, db):
    copy = {STAR: STAR, **db.mapped_ids(SRC_USER, ("contact_group",))}
    made = set(db.mapped_ids(SRC_USER, ("contact", "contact_group")).values())
    yield "contacts nobody made", "", [], [r for r, c in tgt.contacts.items() if r not in made and not c["names"][0]["givenName"].startswith("own-")]
    yield "labels nobody made", "", [], [g for g in tgt.groups if g not in made]
    for g, v in src.groups.items():
        yield "label name", g, v["name"], tgt.groups.get(copy.get(g), {}).get("name")
    dropped = {t for g, t in copy.items() if g not in src.groups and g != STAR}      # deleted in the old account: it stays, with who has it
    for r, c in src.contacts.items():
        t = db.get_target_id(SRC_USER, r, "contact")
        there = tgt.contacts.get(t)
        for k in ("names", "emailAddresses", "phoneNumbers", "biographies", "events"):
            value = lambda who: [v.get("givenName") or v.get("value") or v.get("date") for v in who.get(k) or []]
            yield f"contact {k}", r, value(c), there and value(there)
        photo = [p["url"] + "=s0" for p in c.get("photos") or []]
        yield "contact photo", r, photo, there and [base64.b64decode(there["_photoBytes"]).decode() for _ in "x" if "_photoBytes" in there]
        yield "contact labels", r, {copy[m["contactGroupMembership"]["contactGroupResourceName"]] for m in c["memberships"]}, \
            there and {g for g, rows in tgt.group_members.items() if t in rows and g not in dropped}


# -- to-do lists --------------------------------------------------------------
class OldTasks(Someone):
    FIRST = "list list task task task task task subtask".split()
    OPS = "list task subtask rename_list rename note no_note due no_due complete reopen move nest reorder delete delete_list".split()

    def _all(self, svc=None):
        return [(l, t) for l, rows in self.s.task_store.items() for t in rows]

    list = lambda self: self.s.add_list(self.name("list"))

    def rename_list(self):
        l = self.pick(self.s.lists)
        self.s.lists[l]["title"] = self.name("renamed")
        return l

    def _edit(self, at=None, **kw):
        l, t = at or self.pick(self._all())
        self.s.edit_task(l, t["id"], updated=self.now(), **{k: v for k, v in kw.items() if v is not None})
        for k in [k for k, v in kw.items() if v is None]:
            t.pop(k, None)
        return t["id"]

    def task(self, title="task", parent=None):
        l = parent and parent[0] or self.pick(self.s.lists)
        self.s.add_task(l, self.name(title), parent=parent and parent[1]["id"])
        return self._edit((l, self.s.task_store[l][-1]))

    def subtask(self):
        l, t = self.pick(self._all())
        return None if t.get("parent") else self.task("sub", (l, t))

    rename = lambda self: self._edit(title=self.name("renamed"))
    note = lambda self: self._edit(notes=self.name("note"))
    no_note = lambda self: self._edit(notes=None)
    due = lambda self: self._edit(due=f"2027-01-{self.r.randint(1, 28):02d}T00:00:00.000Z")
    no_due = lambda self: self._edit(due=None)
    complete = lambda self: self._edit(status="completed", completed=self.now())
    reopen = lambda self: self._edit(status="needsAction", completed=None)

    def move(self):      # its subtasks go with it
        (l, t), to = self.pick(self._all()), self.pick(self.s.lists)
        if to != l and not t.get("parent"):
            for x in [x for x in self.s.task_store[l] if x is t or x.get("parent") == t["id"]]:
                self.s.task_store[l].remove(x), self.s.task_store[to].append(x)
                x["updated"] = self.now()
            return t["id"]

    def delete(self):
        l, t = self.pick(self._all())
        if len(self._all()) > 5:
            self.s.task_store[l] = [x for x in self.s.task_store[l] if t["id"] not in (x["id"], x.get("parent"))]
            return t["id"]

    def delete_list(self):      # never Google's own, the first
        l = self.pick([*self.s.lists][1:])
        if l and len(self._all()) - len(self.s.task_store[l]) > 5:
            self.s.lists.pop(l), self.s.task_store.pop(l)
            return l

    def nest(self):      # under another task, or out from under one
        l, t = self.pick(self._all())
        rows = self.s.task_store[l]
        if not any(x.get("parent") == t["id"] for x in rows):
            over = self.pick(x["id"] for x in rows if not x.get("parent") and x is not t)
            return self._edit((l, t), parent=None if t.get("parent") and self.r.random() < .5 else over or t.get("parent"))


    def reorder(self):
        """One dragged to another place among the others."""
        l, t = self.pick(self._all())
        row = [x["id"] for x in self.s.in_order(l, t.get("parent")) if x is not t]
        if row:
            self.s._put(l, t, self.pick([None, *row]))
            return t["id"]


class NewTasks(Someone):
    OPS = "edit complete delete move reorder rename_list delete_list task".split()

    def _pick(self):
        ids = self.old("task")
        l, t = self.pick((l, t) for l, rows in self.s.task_store.items() for t in rows if t["id"] in ids) or (None, None)
        under = [x for x in self.s.task_store[l] if x.get("parent") == t["id"]] if t else []
        return l, t, under, {ids.get(x["id"]) for x in [t, *under] if x}

    def _at(self, i, svc=None):
        return next(((l, t) for l, rows in (svc or self.s).task_store.items() for t in rows if t["id"] == i), (None, None))

    def _home(self, item):
        """The copy of the list a task is in today."""
        return self.db.get_target_id(SRC_USER, self._at(item, self.src)[0] or "", "task_list")

    def _change(self, key, **kw):
        _, t, _, ids = self._pick()
        if t:
            t.update(kw, updated=LATE)
            now = lambda: self._at(t["id"])[1]
            return ids, (key, t["id"]), lambda: now() is None or now()[key] == kw[key]

    edit = lambda self: self._change("title", title=self.name("task"))
    complete = lambda self: self._change("status", status="completed", completed=LATE)

    def delete(self):
        l, t, under, ids = self._pick()
        if t:
            gone = [x["id"] for x in [t, *under]]
            self.s.task_store[l] = [x for x in self.s.task_store[l] if x["id"] not in gone]
            return ids, ("gone", t["id"]), lambda: not any(self._at(i)[1] for i in gone) and gone[0] in self.old("task")

    def move(self):
        l, t, under, ids = self._pick()
        if t and not t.get("parent") and (to := self.pick(x for x in self.s.lists if x != l)):
            item = self.old("task")[t["id"]]
            self.s.tasks().move(tasklist=l, task=t["id"], destinationTasklist=to).execute()
            for x in [t, *under]:
                self._at(x["id"])[1]["updated"] = LATE
            return ids, ("list", t["id"]), self.until(lambda: self._home(item) == to, lambda: self._at(t["id"])[0] in (to, None))

    def reorder(self):
        """The list's first task goes to the end: it stays under the one that was last, whatever comes between."""
        ids = self.old("task_list")
        if l := self.pick(l for l in self.s.lists if l in ids and len(self.s.in_order(l)) > 1):
            first, *_, last = self.s.in_order(l)
            self.s.tasks().move(tasklist=l, task=first["id"], previous=last["id"]).execute()
            place = lambda t: [x["id"] for x in self.s.in_order(l)].index(t["id"])
            both = lambda: {first["id"], last["id"]} <= {x["id"] for x in self.s.in_order(l)}
            return {("order", ids[l])}, ("order", l), self.until(lambda: self._agreed(ids[l], l), lambda: not both() or place(first) > place(last))

    def _agreed(self, there, here):
        rows = orders(self.src.task_store[there], self.db.mapped_ids(SRC_USER, ("task",)), {t["id"]: t for t in self.s.task_store[here]})
        return all(want == have for want, have in rows)

    def rename_list(self):
        ids = self.old("task_list")
        if l := self.pick(l for l in self.s.lists if l in ids):
            n = self.s.lists[l]["title"] = self.name("list")
            return {ids[l]}, ("list name", l), lambda: l not in self.s.lists or self.s.lists[l]["title"] == n

    def delete_list(self):      # never Google's own, the first
        ids, tasks = self.old("task_list"), self.old("task")
        if l := self.pick(l for l in [*self.s.lists][1:] if l in ids):
            self.s.lists.pop(l)
            gone = {tasks.get(t["id"]) for t in self.s.task_store.pop(l, [])}
            return {ids[l], *gone}, ("list gone", l), lambda: (
                l not in self.s.lists and self.db.get_target_id(SRC_USER, ids[l], "task_list") == l)

    def task(self):
        l = self.pick(self.s.lists)
        i = self.s.add_task(l, self.name("mine"))
        return set(), ("own", i), lambda: self._at(i)[1] is not None or l not in self.s.lists

    def excuses(self, kind, item, was, now, theirs):
        l, t = self._at(self.db.get_target_id(SRC_USER, item, "task"))
        over = t and t.get("parent")
        gone = kind != "list name" and self._home(item) not in self.s.lists
        return (item in theirs or kind == "list order" and ("order", item) in theirs
                or gone and (t is None or kind in ("task list", "task parent"))      # put in a list they deleted: it stays where it was
                or kind == "task list" and over and self.old("task").get(over) in theirs      # it is where its parent is, which they moved
                or kind == "task parent" and was and self._at(was)[1] is None)      # under a task they deleted


def judge_tasks(src, tgt, db):
    where = {t["id"]: (l, t) for l, rows in tgt.task_store.items() for t in rows}
    for l, v in src.lists.items():
        copy = db.get_target_id(SRC_USER, l, "task_list")
        yield "list name", l, v["title"], tgt.lists.get(copy, {}).get("title")
        rows = [*orders(src.task_store[l], db.mapped_ids(SRC_USER, ("task",)), {t["id"]: t for t in tgt.task_store.get(copy, [])})]
        yield "list order", l, [want for want, _ in rows], [have for _, have in rows]
        for t in src.task_store[l]:
            at, there = where.get(db.get_target_id(SRC_USER, t["id"], "task"), (None, {}))
            yield "task list", t["id"], copy, at
            yield "task parent", t["id"], db.get_target_id(SRC_USER, t.get("parent") or "", "task"), there.get("parent")
            for k in ("title", "notes", "status", "completed", "due"):
                yield f"task {k}", t["id"], t.get(k) or "", there.get(k) or ""
    copies = set(db.mapped_ids(SRC_USER, ("task",)).values())
    yield "tasks nobody made", "", [], [i for i, (_, t) in where.items() if i not in copies and not t["title"].startswith("own-")]
    lists = set(db.mapped_ids(SRC_USER, ("task_list",)).values())
    yield "lists nobody made", "", [], [l for l in [*tgt.lists][1:] if l not in lists]


# -----------------------------------------------------------------------------
SERVICES = {
    "mail": ("gmail", GmailMigrator, OldMail, NewMail, judge_mail,
             lambda late, since: dict(delta=late, since_epoch_days=2 if late else 0, drive_in_scope=False)),
    "calendars": ("calendar", CalendarMigrator, OldCalendar, NewCalendar, judge_calendar,
                  lambda late, since: dict(delta=late, updated_min=since)),
    "contacts": ("people", ContactsMigrator, OldContacts, NewContacts, judge_contacts, lambda *_: {}),
    "tasks": ("tasks", TasksMigrator, OldTasks, NewTasks, judge_tasks, lambda *_: {}),
}


def both_sides(service, seed, used, auth, db, settings, monkeypatch):
    """The two accounts before a migration, and what runs a pass."""
    api, Migrator, _, _, _, how = SERVICES[service]
    src, tgt = getattr(auth, f"source_{api}")(SRC_USER), getattr(auth, f"target_{api}")(TGT_USER)
    bulk_seed_identities(db, [(p, NEW[p]) for p in (BOB, EVE)])
    settings.migrate_calendar_acls = settings.migrate_secondary_calendars = settings.migrate_gmail_settings = True
    monkeypatch.setattr("resilience.RateLimiter.acquire", lambda self, *a, **k: None)
    monkeypatch.setattr("verify_gmail_quota.MailboxBudget.acquire", lambda self, *a, **k: None)
    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout=0: io.BytesIO(url.encode()))
    if service == "tasks":
        tgt.children_follow = bool(seed % 2)      # Google does not say
        if used or seed % 3:
            src.give_main_list("Main"), tgt.give_main_list()
    return src, tgt, lambda late=False, since=None: Migrator(auth, db, settings, SRC_USER, TGT_USER).run(**how(late, since))


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("used", [False, True], ids=["the old side alone", "both sides"])
@pytest.mark.parametrize("service", SERVICES)
def test_a_random_history(auth, db, settings, identity, monkeypatch, service, used, seed):
    _, _, Old, New, judge, _ = SERVICES[service]
    src, tgt, run = both_sides(service, seed, used, auth, db, settings, monkeypatch)
    rnd = random.Random(seed)
    old = Old(src, rnd)
    for op in Old.FIRST * (3 if used else 1):
        old.play(op)
    run()
    new, theirs, made = New(tgt, rnd, src, db), set(), {}
    wrong = [("not migrated", *p) for p in judge(src, tgt, db) if p[2] != p[3]]
    settings.keep_deletions = used
    for n in range(5):
        if wrong:      # what follows the first fault can be its echo
            break
        since = old.now()
        old.log.append(f"catch-up {n}"), new.log.append(f"catch-up {n}")
        for _ in range(rnd.randint(1, 6)):
            old.play(*Old.OPS)
        for _ in range(rnd.randint(0, 3) if used else 0):
            op, did = new.play(*New.OPS)
            if did:
                theirs |= did[0]
                made[did[1]] = op, did[2]
        stats = run(True, since)
        wrong += [("undone", op, *key) for key, (op, holds) in made.items() if not holds()]
        wrong += [("not followed", *p) for p in judge(src, tgt, db) if p[2] != p[3] and not (used and new.excuses(*p, theirs))]
        if stats.get("failed"):
            wrong.append(("failed", *map(tuple, db.conn.execute("SELECT item_id, item_type, error_message FROM audit_log WHERE status='FAILED'"))))
    assert not wrong, "\n".join(map(str, [*wrong, "in the old account:", *old.log, "in the new one:", *new.log]))


# Named by the check, and left to a person: an event somebody cancelled there, access they gave, and all that somebody writes
# or sets in their own mailbox.
STAYS = {"mail": {*OldMail.OPS, *NewMail.OPS} - set("read star archive tag untag bin unbin not_spam delete".split()),
         "calendars": set("cancel switch share share_primary".split())}
CHECKED_AS = {"mail": "gmail", "calendars": "calendar"}


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("service", SERVICES)
def test_the_check_names_every_change_and_the_repair_undoes_it(auth, db, settings, identity, monkeypatch, service, seed):
    """Right after a migration the one-to-one check names nothing (but the guests of one changed day, which Google does not
    take). Then one thing at a time is changed on the copies: the check names it, unless somebody there only added something of
    their own, and where nobody works there yet one repair puts it back (lesson 265)."""
    _, _, Old, New, judge, _ = SERVICES[service]
    src, tgt, run = both_sides(service, seed, True, auth, db, settings, monkeypatch)
    old, kind = Old(src, random.Random(seed)), CHECKED_AS.get(service, service)
    for op in Old.FIRST * 2 + Old.OPS:
        old.play(op)
    assert not run().get("failed")
    wrong = lambda: [p for p in judge(src, tgt, db) if p[2] != p[3]]
    assert not wrong()

    def guests_of_a_day(i):
        return service == "calendars" and all(d.startswith("attendees: ") for d in i["diffs"]) and any(
            rows[i["source"]].get("recurringEventId") in rows for rows in (src.store, *src.cal_events.values()) if i["source"] in rows)

    def check():
        if service == "mail":      # Google's change history forgets: everything is read again
            tgt.history_floor = tgt._hist = tgt._hist + 1
        tgt.sync_expired = True
        res = verify_sample.run(auth, db, settings, [SRC_USER], (kind,), progress=lambda *_: None)["users"][SRC_USER][kind]
        res["differences"] = [i for i in res["differences"] if not guests_of_a_day(i)]
        found = [res[k] for k in ("differences", "missing", "extras", "duplicates", "notCopied", "errors")]
        found += [(c["key"], c.get("note")) for c in res["checks"] if c["status"] not in ("MATCHED", "EMPTY") and not c["key"].endswith(".items")]
        return res, [x for x in found if x], [n for n in res["notes"] if "old calendar" in n]      # only remarked upon (compare_event)
    assert check()[1:] == ([], [])
    ledger = sqlite3.connect(":memory:", check_same_thread=False)
    db.conn.backup(ledger)
    only_read = copy.copy(settings)
    only_read.source_read_only = True
    for cls in (Old, New):
        for op in dict.fromkeys(cls.OPS):
            if service == "contacts" and cls is Old and op in ("join", "leave", "star", "unstar", "delete_group"):
                continue      # NewContacts does these as Google keeps them for a contact made through its interface
            before = copy.deepcopy({k: v for k, v in vars(tgt).items() if isinstance(v, (dict, list, set))})
            someone = cls(tgt, random.Random(seed), src, db) if cls is New else cls(tgt, random.Random(seed))
            someone.n = 1000
            if service == "calendars":      # a calendar's own person is there already
                tgt.acls["primary"] = copy.deepcopy(before["acls"].get("primary", []))
            _, did = someone.play(op)
            differs = lambda: [p for p in wrong() if "nobody made" not in p[0]]
            (res, found, remarks), seen = check(), differs()
            assert found or remarks or not seen, f"{op} of {did}: {seen} is not named"
            assert did or seen or not found, f"nothing changed, and the check says {found}"
            nameless = [i for k in ("differences", "missing", "duplicates", "notCopied") for i in res[k]
                        if known_issues.classify(kind, {"notCopied": i} if k == "notCopied" else i) == "unclassified"]
            assert not nameless, f"{op}: no known problem is called {nameless}"
            if found and op not in STAYS.get(service, ()) and "status: '" not in str(found):      # a day cancelled, or not
                done = verification_repairs.scoped_repair(auth, db, only_read, SRC_USER, {kind: res}, progress=lambda *_: None)
                again = check()[1:]
                assert again == ([], []) and not differs(), (
                    f"{op} of {did}\nnamed: {found}\nrepair: {done}\nafter it: {again} {differs()}")
            for k, v in before.items():
                setattr(tgt, k, v)
            ledger.backup(db.conn)
            db._mapping_cache.clear()
