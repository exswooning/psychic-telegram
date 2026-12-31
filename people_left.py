"""
people_left.py -- somebody whose account was switched off, deleted or given another address, on either side, while the
migration goes on.

Every run looks before it writes anything. Who is gone is left out and said once, everyone else goes on, and when the account
is back the next run goes on with them by itself, from the day it stopped reading them. Another address is followed: it is the
same account, known by its permanent Google id.

Until 31 Dec 2026 every catch-up tried them again and ended FAILED, naming too few licences as the reason; an account deleted
in the new Workspace was made again, empty and with a licence; one such person held Google's mail import, and with no other
new mail no check followed for the whole client; and the check could not read them, so the client's verdict stayed "not
verified" for good (lessons 226 and 227).

In the ledger they are identity_map.entity_type 'left' instead of 'user', which every loop over a migration's people asks for:
notes say why, status_at when the last run that read everyone began. The old Workspace is only ever read.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from googleapiclient.errors import HttpError

import domain_guard
import domain_rename
import run_watch
import switch_addresses

log = logging.getLogger(__name__)
LONGEST = 90      # days a catch-up can look back
DELETED = "was deleted"


def look(auth, db, settings, only=None, services=frozenset(), delta=False) -> tuple:
    """(the days this run must look back for whoever is back, 0 when nobody is; `only`, the people it was started for, by
    their present addresses). What cannot be read, or said, leaves everybody where they were."""
    try:
        if settings.dry_run or getattr(settings, "source_auth", "admin") == "user":      # no admin there to ask
            return 0, only
        return _look(auth, db, settings, only, set(services), delta)
    except Exception as exc:      # noqa: BLE001 - never stops a run
        log.warning("could not look who has left; everyone is tried: %s", str(exc)[:300])
        return 0, only


def _look(auth, db, settings, only, services: set, delta: bool) -> tuple:
    with db.write() as c:      # nothing of theirs is there (yet, or after a wipe): whoever gets the address next is as good
        c.execute("DELETE FROM account_ids WHERE side='target' AND email IN (SELECT lower(target_email) FROM identity_map i "
                  "WHERE NOT EXISTS (SELECT 1 FROM id_mapping m WHERE m.source_user=i.source_email))")
    known = {(side, email): i for side, email, i in db.conn.execute("SELECT side, email, google_id FROM account_ids")}
    old = _Side("source", auth.source_directory(), settings.source_admin, known)
    new = _Side("target", auth.directory("target"), settings.target_admin, known)
    now_called = _follow(db, old)
    _follow(db, new)
    only = [now_called.get(u.lower(), u) for u in only or ()] or only
    chosen = {u.lower() for u in only or ()}
    everyone = [r for r in db.all_identities() if r["entity_type"] in ("user", "left") and r["target_email"]]
    arrived = {u for (u,) in db.conn.execute("SELECT DISTINCT source_user FROM id_mapping")}
    gone, back, news = {}, [], False
    for r in everyone:
        source, target, out = r["source_email"], r["target_email"].lower(), r["entity_type"] == "left"
        # A full run tries whoever nothing arrived for: this may be their first.
        if chosen and source not in chosen or not (delta or out or source in arrived):
            continue
        here = old.what(source)
        there = new.what(target, source in arrived, domain_guard.former_address(target, settings.account_id))
        if None in (here, there):      # Google did not say: as they were
            continue
        why = " and ".join(f"{who} {what} in the {side} Workspace" for who, what, side in
                           ((source, here, "old"), (target, there, "new")) if what)
        if why and not (out and why == r["notes"]):
            gone[source] = why
            news = news or not out or DELETED in there and f"{target} {there}" not in (r["notes"] or "")
        elif not why and out and (not delta or db.services_done(source) & run_watch.WINDOWED <= services):
            back.append(r)      # not by a catch-up of Drive alone: it would not read the days they were away
    still = {r["source_email"]: r["notes"] for r in everyone if r["entity_type"] == "left" and r not in back} | gone
    if gone and len(still) == len(everyone):
        # ponytail: everybody at once is an ending or a mistake, and a run needs somebody; they are tried as ever.
        log.warning("everyone's account is gone, so nobody more is left out: %s", "; ".join(gone.values()))
        gone = {}
    since = run_watch.last_full_run(settings.account_id) if gone else None
    if gone and news:      # said before it is written down: nobody is left out without a word
        domain_rename._incident(settings.account_id, "left", "Someone's account was switched off or deleted",
                                _say(list(still.values()), since))
    with db.write() as c:
        c.executemany("UPDATE identity_map SET status_at=CASE entity_type WHEN 'left' THEN status_at ELSE ? END, "
                      "entity_type='left', notes=? WHERE source_email=?",
                      [(f"{since:%Y-%m-%dT%H:%M:%SZ}" if since else None, why, s) for s, why in gone.items()])
        c.executemany("UPDATE identity_map SET entity_type='user', notes='' WHERE source_email=?",
                      [(r["source_email"],) for r in back])
        c.executemany("INSERT OR REPLACE INTO account_ids(side, email, google_id) VALUES (?,?,?)",
                      [(s.name, a, i) for s in (old, new) for a, i in s.seen.items() if known.get((s.name, a)) != i])
    for r in back:
        log.info("back again, the run goes on with them: %s", r["source_email"])
        if not delta:      # a full run opens nobody who is finished: their mail and calendar are read whole
            db.reopen_identity(r["source_email"], run_watch.WINDOWED)
    out = [r["notes"] for r in db.all_identities() if r["entity_type"] == "left"]
    for why in out:
        log.info("left out: %s", why)
    if not out:
        domain_rename._close(settings.account_id, ("left",), "every account is there again, and the run goes on with it")
    now = datetime.now(timezone.utc)
    return max((min(LONGEST, (now - datetime.fromisoformat(r["status_at"])).days + 2) if r["status_at"] else LONGEST
                for r in back), default=0), only


class _Side:
    """One Workspace's people as Google lists them now, and the accounts this migration knows there."""

    def __init__(self, name: str, directory, admin: str, known: dict):
        self.name, self.directory, self.known, self.seen = name, directory, known, {}
        holders = switch_addresses._holders(directory, "users")
        self.ids = {h["id"]: h for h in holders}
        self.by = {a: h for h in holders for a in h["addresses"]}
        if (admin or "").lower() not in self.by:
            raise ValueError(f"the list of people does not name {admin}, so it is not the whole list")

    def renamed(self, address: str) -> str:
        """What the account this migration knows by `address` is called now, on the same domain; "" when that is its
        address. Another domain is the switch under way: domain_rename follows it, for everyone at once."""
        now = (self.ids.get(self.known.get((self.name, address))) or {}).get("main") or address
        return now if now != address and now.partition("@")[2] == address.partition("@")[2] else ""

    def what(self, address: str, arrived: bool = True, former: str | None = None) -> str | None:
        """"" while the account behind `address` can be used, else what became of it; None when Google does not say.
        `former`: the address before a domain switch. Nothing `arrived`: no account there yet is no deleted one."""
        key = self.known.get((self.name, address))
        h = self.ids.get(key) if key else self.by.get(address) or self.by.get(former)
        if h:
            if h["main"] == address:
                self.seen[address] = h["id"]
            now = self.renamed(address) if key else ""
            return "is switched off" if h["off"] else f"is {now} now" if now else ""
        try:
            self.directory.users().get(userKey=key or address).execute(num_retries=3)
        except HttpError as exc:
            if exc.resp.status != 404:
                return None
            if arrived:
                return DELETED + (", and another account has the address now," if address in self.by else "")
        return ""


def _follow(db, side: _Side) -> dict[str, str]:
    """Somebody given another address: the ledger names them as they are called now, the way it does everyone after a
    domain switch. {former address: present one}."""
    followed = {}
    column = f"{side.name}_email"
    theirs = {r[column].lower(): r["target_email"] for r in db.all_identities() if r[column]}
    for was, to in sorted(theirs.items()):
        now = side.renamed(was)
        if not now or now in theirs:
            continue
        try:
            with db.write() as c:      # ponytail: reads the whole ledger once for each of them; fine for a few
                # Somebody's former address, given to them since: it names nobody else any more.
                c.execute("DELETE FROM colleague_map WHERE source_email=?", (now,))
                domain_rename._rewrite(c, [{"side": side.name, "from_domain": was, "to_domain": now}], True)
                if side.name == "source":      # shares and events there can still name the former address
                    c.execute("INSERT OR IGNORE INTO colleague_map(source_email, target_email) VALUES (?,?)", (was, to))
        except ValueError as exc:
            log.warning("%s is %s now, and the ledger could not follow: %s", was, now, exc)
            continue
        side.known[(side.name, now)] = side.known.pop((side.name, was))
        theirs[now] = theirs.pop(was)
        followed[was] = now
        db._identity_cache = None
        with db._cache_lock:
            db._mapping_cache.clear()
        log.info("%s is %s now in the %s Workspace; the migration goes on under that address", was, now,
                 "old" if side.name == "source" else "new")
    return followed


def lost_account(db) -> set[str]:
    """Who is left out because their account in the new Workspace was deleted."""
    return {r["source_email"] for r in db.all_identities() if r["entity_type"] == "left"
            and f"{r['target_email'].lower()} {DELETED}" in (r["notes"] or "")}


def _say(what: list[str], since) -> str:
    text, them = "; ".join(what), "this person" if len(what) == 1 else "these people"
    again = [say for has, say in (
        ("is switched off", "switch the account on again (admin.google.com, Directory, Users)"),
        (DELETED, "bring a deleted account back within 20 days (admin.google.com, Directory, Users, More options, "
                  "Recently deleted users)"),
        (" now in the ", "give the account its former address back")) if has in text]
    return " ".join(filter(None, (
        f"{text}. Every run leaves {them} out now and goes on for everyone else.",
        f"What was migrated until {since:%d %b %Y} stays in the new Workspace." if since and "in the old" in text else "",
        f"If they left, nothing needs doing: close this problem. If not, {', or '.join(again)}. The next catch-up then goes "
        "on with them by itself.",
        "To give them another account instead, connect them to it on the User map page: they are then migrated again from "
        "the start." if re.search(DELETED + "[^@]* in the new", text) else "",
        "If the account that has the address now is theirs, take them off that page, save, and connect them again."
        if re.search(DELETED + ", and another[^@]* in the new", text) else "")))
