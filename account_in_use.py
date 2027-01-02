"""Has somebody started working in this new account?

From that day a difference from the old account is as likely their own work as a copying fault, and Bitport used to
undo it: a catch-up made a deleted label, contact or task list again, gave removed access back and wrote an old edit
over a new one; the repair after a check marked read mail unread and put archived mail back in the inbox (lesson 210).
So catch-ups and automatic repairs then only add what never arrived (`keep_deletions`). A full run, and a repair an
operator asks for, still put everything back."""
from __future__ import annotations

import ast
import copy
import json
import logging
import sqlite3
from datetime import datetime, timedelta

from db import _digest, utc_now
from link_rewrite import OLD_LINK, OLD_LINKS_INSIDE
from verification_reads import status_of

log = logging.getLogger(__name__)
UNUSED = "unused-until"      # event stamp: the last time the account was seen without a sign-in
GUEST_SINCE = "a guest got their new account after it came"      # the check, of a meeting that still has their old address


def in_use(auth, db, source_user: str, target_user: str) -> bool:
    """Somebody has signed in to the account. The administrator's own counts from the first item on: setup's sign-in comes
    before that; the mail import's comes after, so an admin nearly always counts as in use.
    An answer Google does not give counts as in use: a named difference is better than somebody's work undone."""
    if auth is None:
        return False
    first = db.conn.execute("SELECT MIN(created_at) FROM id_mapping WHERE source_user=?", (source_user,)).fetchone()[0]
    if not first:
        return False
    if signed_in_since(auth, target_user, first):
        return True
    db.stamp_event(source_user, UNUSED, utc_now())
    return False


def signed_in_since(auth, target_user: str, since: str, asked: dict | None = None) -> bool:
    """`since` is for the administrator alone. Everybody else stays signed in for weeks, on a phone for good, and Google dates only
    the sign-in itself: whoever had opened their account before the migration began read as not working there, and a catch-up
    put back what they did (lesson 328). `asked`: the answers so far, {account: its last sign-in}, for a caller with the
    same people many times."""
    asked = {} if asked is None else asked
    if target_user not in asked:
        try:
            asked[target_user] = auth.directory("target").users().get(
                userKey=target_user, fields="lastLoginTime").execute().get("lastLoginTime") or ""
        except Exception as exc:      # noqa: BLE001
            log.warning("could not read when %s last signed in; treated as in use: %s", target_user, exc)
            asked[target_user] = "9999"
    admin = target_user.lower() == (getattr(getattr(auth, "settings", None), "target_admin", "") or "").lower()
    return asked[target_user][:19] > (since[:19] if admin else "1971")      # 1970: never


def edited_there(db, source_user: str, source_id: str, kind: str, updated: str | None) -> bool:
    """The copy changed over an hour after Bitport last wrote it (its photo and groups follow within the hour)."""
    row = db.get_audit(source_user, source_id, kind)
    if not row or not updated:
        return False
    wrote = datetime.fromisoformat(row["timestamp"][:19]) + timedelta(hours=1)
    return updated[:19] > wrote.isoformat()


def kept_time(db, source_user: str, source_id: str, kind: str, updated: str | None) -> str | None:
    """Bitport is about to put a copy in another list, or a label on it, which moves the copy's own time as an edit does.
    `updated` is that time from before. What the person had edited by then stays known as theirs: the record then keeps
    its time, given here. None: nobody had, and the record says now."""
    return db.get_audit(source_user, source_id, kind)["timestamp"] if edited_there(db, source_user, source_id, kind, updated) else None


def written_now(db, source_user: str, source_ids, kind: str) -> None:
    """Bitport moved these copies' own time just now, without writing them again: whatever moves it later is the person's."""
    with db.write() as conn:
        conn.executemany("UPDATE audit_log SET timestamp=? WHERE source_user=? AND item_id=? AND item_type=?",
                         [(utc_now(), source_user, i, kind) for i in source_ids])


def content_written(db, source_user: str, source_id: str, old_side: bool = False) -> None:
    """Bitport wrote this Drive copy's content just now: a version up to here is its own (copy_edited). `old_side`: it
    now holds the old side's content, so nobody has to choose between two versions any more."""
    db.stamp_event(source_user, f"drive-write:{source_id}", utc_now())
    if old_side:
        settled(db, source_user, source_id)


def settled(db, source_user: str, source_id: str) -> None:
    """Nobody has to look at this file any more: its note about an edit goes."""
    with db.write() as conn:
        conn.execute("DELETE FROM audit_log WHERE source_user=? AND item_id=? AND item_type='file_edited_twice'",
                     (source_user, source_id))


def versions(svc, file_id: str, call, **kw) -> list[tuple[str, bool]]:
    """(when, in the name of the account asked) for every version of a Drive file's content. Google lists every edit as a
    version with the file's own time; a rename, a share and a comment move that time and add no version (read on
    infinexcreation.com's files, 31 Dec 2026)."""
    out, page = [], None
    while True:
        r = call(lambda p=page: svc.revisions().list(
            fileId=file_id, pageSize=1000, pageToken=p,
            fields="nextPageToken,revisions(modifiedTime,lastModifyingUser(me))").execute(), write=False, **kw) or {}
        out += [(v.get("modifiedTime") or "", bool((v.get("lastModifyingUser") or {}).get("me"))) for v in r.get("revisions") or []]
        page = r.get("nextPageToken")
        if not page:
            return out


def last_write(db, source_user: str, source_id: str) -> str:
    """When Bitport last wrote this copy's content, by its own records; "" for a file it has none of."""
    first = db.get_audit(source_user, source_id, "file")
    if not first:
        return ""
    links = db.get_audit(source_user, source_id, "link_rewrite")
    try:      # a repair's write from before content_written: only its record tells
        repaired = db.conn.execute("SELECT checked_at FROM finding_repair_actions WHERE source_user=? AND service='drive' AND "
                                   "item_id=? AND detail LIKE '%supported content/grants%'", (source_user, source_id)).fetchone()
    except sqlite3.OperationalError:      # no repair yet: no table
        repaired = None
    return max(x[:19] for x in (first["timestamp"], links["timestamp"] if links else "", repaired[0] if repaired else "",
                                db.event_stamp(source_user, f"drive-write:{source_id}") or ""))


def copy_edited(db, svc, call, source_user: str, source_id: str, target_id: str, by_time: bool = False) -> str | None:
    """The time of a copy somebody edited in the new Workspace after Bitport last wrote its content; None when nobody
    did. Judged by its versions, for whoever made the edit: a colleague can work in a copy whose owner has not signed in
    yet. Until lesson 229 only the copy's time told, and any share or rename that followed put it back: the next change
    on the old side then went over their work. Bitport writes in the owner's name, so a version in that name from before
    they were first seen signed in is its own, recorded or not (a Doc repaired by hand on 30 Dec 2026 read as edited).
    `by_time`: the account is in use, so a copy whose versions cannot be read is judged by its time."""
    ours = last_write(db, source_user, source_id)
    if not ours:
        return None
    later = lambda t: (datetime.fromisoformat(t[:19]) + timedelta(minutes=1)).isoformat()      # two clocks: Google's and ours
    owner = later(max(ours, db.event_stamp(source_user, UNUSED) or ""))
    ours = later(ours)
    now = lambda: (call(lambda: svc.files().get(fileId=target_id, fields="modifiedTime", supportsAllDrives=True).execute(),
                        write=False) or {}).get("modifiedTime") or ""
    try:
        edits = [t for t, mine in versions(svc, target_id, call) if t[:19] > (owner if mine else ours)]
        return max(*edits, now()) if edits else None
    except Exception as exc:      # noqa: BLE001 - gone, or a type without versions
        log.info("[%s] could not read the versions of %s: %s", source_user, target_id, exc)
    try:
        seen = now() if by_time else ""
    except Exception:      # noqa: BLE001
        return None
    return seen if seen[:19] > ours else None


def careful(settings):
    """These settings, for a person whose new account is in use."""
    out = copy.copy(settings)
    out.keep_deletions = True
    return out


def only_never_arrived(per: dict) -> dict:
    """A check's findings without what the person may have done themselves: what is left is only what never came. That
    includes a link to a file that came later, whatever they wrote around it, a guest's new address in a meeting nobody
    touched, and the comments on a file, which tell by themselves whether somebody did (migration_comments.reconcile)."""
    out = copy.deepcopy(per)
    for result in out.values():
        for item in result.get("differences") or []:
            if item.get("scope") != "drive-comments":
                diffs = [str(d) for d in item.get("diffs") or []]
                ours = [d for d in diffs if OLD_LINK in d or d.startswith(OLD_LINKS_INSIDE)]
                item["diffs"] = diffs if all(d in ours or GUEST_SINCE in d for d in diffs) else ours
        for category, kept in (("differences", lambda i: i["diffs"]), ("missing", lambda i: False), ("duplicates", lambda i: False)):
            if result.get(category):
                result[category] = [i for i in result[category] if kept(i)]
        if (result.get("sharing") or {}).get("external"):
            result["sharing"]["external"] = {}
        if result.get("errors"):      # a task list they deleted reads as a 404
            result["errors"] = [e for e in result["errors"] if not ("task list" in str(e) and status_of(e) == 404)]
    return out


def keeps(settings) -> bool:
    return bool(getattr(settings, "keep_deletions", False))


def follows(db, settings, source_user: str, key: str, value, shown) -> bool:
    """Whether the name, look or place something has in the old account (a label, a calendar, a task) is to be put on its
    copy: it changed there since it was last put there, and nobody changed the copy (`shown`) meanwhile. The first time it
    is only noted, for whoever works in the new account may have made the difference; with nobody there it is put right."""
    if settings.dry_run:
        return False
    known = db.mirror_fingerprint(source_user, f"setting:{key}")
    if value == shown or (not known and keeps(settings)):
        if not known or {known["revision"], known["tgt_version"]} != {_digest(value)}:
            db.setting_carried(source_user, key, value, value)
        return False
    return db.setting_due(source_user, key, value, shown)


def taken_along(db, source_user: str, key: str, was, now) -> None:
    """Bitport's own move of a task took this one, under it, along: that it is somewhere else now is not the person's doing."""
    known = db.mirror_fingerprint(source_user, f"setting:{key}")
    if known and known["tgt_version"] == _digest(was):
        db.setting_carried(source_user, key, now, now)


# ---------------------------------------------------------------------------
# What they changed themselves is no fault of the migration (lesson 326)
# ---------------------------------------------------------------------------
THEIRS = "THEIRS"      # verification_repair_queue.resolution_reason
FINE = "FINE"      # the same, of what somebody looked at and called fine as it is (verification_repairs.leave_as_it_is)
GONE = "the copy is gone"
TIME = "modified time not preserved"
BOTH = "edited on the source after the copy"      # the next catch-up brings it, or keeps theirs and notes one of these:
TWICE = "edited in the old account and in the new one; the new one's version was kept"
NO_WAY = ("edited in the old Workspace after it was migrated, and Google offers no way to bring that into the new one. "
          "Make the same change there by hand")
# What nobody can do in the new account: a debt of Bitport's, or a change in the old one.
_NOT_THEIRS = (OLD_LINKS_INSIDE, "Drive links still open the old file", BOTH, "message differs", "date differs",
               "shortcut target differs", "type differs", "Drive mimeType differs")
_BITPORTS_DEBT = ("marks", "external-original-access")      # scopes
# Of a Drive file one answer holds for each of these, however it reads today. A share, a setting and a comment stand alone.
_PARTS = {GONE: (GONE, "mapped Drive item is absent"), TIME: (TIME,), "name": ("name differs", "Drive name differs"),
          "place": ("folder path differs", "lies in another folder", "mapped parent folder"),
          "": ("grant missing", "extra grant", "setting not carried", "comment ", "extra target comment")}
# What follows from who has an account, or from what a label is called: a colleague who arrives, or a label renamed in the
# old account, makes such a difference and touches neither item.
_BY_NAME = ("labels ", "attendees", "grant missing", "calendar grant missing")
# What somebody does with an email the moment it is there: reads it, archives it, stars it, bins it.
_HANDLED = tuple(f"labels {what}" for what in (
    "missing on the target: ['INBOX']", "missing on the target: ['UNREAD']", "missing on the target: ['INBOX', 'UNREAD']",
    "added on the target: ['STARRED']", "added on the target: ['TRASH']", "added on the target: ['STARRED', 'TRASH']"))
LOOKS_KEPT = 20_000      # ponytail: of more items with a look of their own nothing is kept, and what differs there stays a finding


class Seen:
    """What the check of one service reads on its way, for set_apart to tell by. Items go by the id they have in the old
    account; `new_items` and `made` go by the new one's."""

    def __init__(self):
        self.was: dict[str, str] = {}      # when the old item last changed (email: the mailbox history's number for that)
        self.looks: dict = {}      # what else there is to an old item, which moves no time of its own
        self.old_items: dict[str, dict] = {}      # Drive: the old items and the folders above them ...
        self.new_items: dict[str, dict] = {}      # ... and the new ones
        self.names: list | None = None      # email: the names of the old mailbox's labels
        self.mail_at: str | None = None      # the number that mailbox's history was at when the check began
        self.lists_gone: list[dict] = []      # to-do lists that are not in the new account any more, each with its error
        self.sampled: set[str] = set()      # files whose comments this check read by chance, and the last one may not have
        self.owed: set[str] = set()      # items with a text whose link still opens an old file that has a copy by now
        self.made: dict[str, str] = {}      # when what Bitport did not bring came to the new account


def set_apart(v, service: str, result: dict, started: str) -> None:
    """Takes what the person changed in the new account themselves out of a check's findings, into result["theirs"], and into
    result["fine"] what somebody called fine as it is (lesson 330). Until lesson 326 one file they renamed, or one email they
    read, kept them at "Needs a look" for good. _Judge tells what is theirs; more than a tenth of everything deleted at once
    stays a finding, for it looks like an accident. result["stamp"] is what the next check goes by, result["matched"] what an
    item left among the findings goes by until it is settled (verification_repairs.enqueue_findings)."""
    if service in ("directory", "chat") or not hasattr(v.db, "write"):      # a profile has its own rule: changed_there
        return
    judge = _Judge(v, service, started)
    result["stamp"] = judge.now
    found = [(category, item) for category in ("differences", "missing") for item in result[category]]
    found += [("errors", item) for item in v.seen.lists_gone]
    if not found and not result["extras"]:
        return
    judge.look_back()
    told, gone = [], set()
    for category, item in found:
        diffs = [str(d) for d in item.get("diffs") or ()] if category == "differences" else [GONE]
        mine = judge.theirs(item, diffs)
        told.append((category, item, diffs, mine))
        gone |= {item["source"] for d in mine if _deleted(d) and not judge.stays(item["source"], d)}
    if len(gone) <= max(10, result["checked"] // 10):
        gone = set()
    left, theirs, fine = ({"differences": [], "missing": []} for _ in range(3))
    called, matched = {}, {}
    for category, item, diffs, mine in told:
        sid = item.get("source")
        if sid in gone:
            mine = [d for d in mine if judge.stays(sid, d)]
        rest = [d for d in diffs if d not in mine]
        if any(d.startswith(BOTH) for d in rest) and sid in judge.known:      # until the next catch-up it is both
            mine += [d for d in judge.known[sid].values() if d not in mine]
        if mine:
            called[sid] = item.get("item") or item.get("name") or v.seen.old_items.get(sid, {}).get("name") or "an item"
            (fine if any(judge.fine(sid, d) for d in mine) else theirs)["differences" if category == "differences" else "missing"].append(
                {**item, "diffs": mine} if category == "differences" else item)
        parts = [rest]
        if sid in judge.twice:      # no catch-up brings that edit: a person chooses, and what else differs is a finding of its own
            edit = [d for d in rest if judge.about(d) in ("content", TIME) and not d.startswith(_NOT_THEIRS)]
            parts = [edit and [judge.twice[sid], *edit], [d for d in rest if d not in edit and not d.startswith(BOTH)]]
        for rest in parts:
            if category == "errors" or not rest and diffs:
                continue
            left[category].append({**item, "diffs": rest} if rest != diffs else item)
            goes_by = [judge.in_order(item, d) for d in rest] if sid else []
            if goes_by and all(goes_by):
                matched[json.dumps(left[category][-1], sort_keys=True, default=str)] = json.dumps(min(goes_by, key=lambda m: m["at"]))
    result.update(left, matched=matched)
    result["errors"] = [e for e in result["errors"] if e not in {i["error"] for i in theirs["missing"] + fine["missing"] if "error" in i}]
    first = _first_item(v.db, v.src_user) or "9999"
    own = [e for e in result["extras"] if (v.seen.made.get(e.get("target")) or "")[:19] > first[:19]]
    if own and judge.at_work():
        result["extras"] = [e for e in result["extras"] if e not in own]
        result["notes"].insert(0, f"{len(own)} {'email(s)' if service == 'gmail' else 'file(s)'} of their own in the new account: not counted")
    if called:
        result.update(theirs=theirs, fine=fine)
        some = list(called.values())[:5]
        result["notes"].insert(0, "Left as it is, for somebody changed it in the new Workspace or called it fine: " + (
            f"{len(called)} email(s)" if service == "gmail" else
            ", ".join(some) + (f" and {len(called) - 5} more" if len(called) > 5 else "")))
        if not any(result[k] for k in ("differences", "missing", "duplicates", "notCopied")):
            for row in result.get("checks") or ():
                row["status"] = "MATCHED" if row["status"] == "DIFFERENCES" else row["status"]


def remember(db, source_user: str, service: str, result: dict) -> None:
    """Keeps what the next check goes by, once this one's findings are saved."""
    from verification_repairs import unread_in
    stamp, _, unread = result.pop("stamp", None), result.pop("matched", None), unread_in(result)
    if stamp and unread is not None:
        db.stamp_event(source_user, f"checked:{service}", json.dumps({**stamp, "unread": sorted(unread)}))


def _deleted(diff: str) -> bool:
    return diff.startswith(_PARTS[GONE]) or diff.startswith("labels added") and "'TRASH'" in diff or diff.startswith("status") and "'cancelled'" in diff


def _first_item(db, source_user: str) -> str | None:
    return db.conn.execute("SELECT MIN(created_at) FROM id_mapping WHERE source_user=?", (source_user,)).fetchone()[0]


class _Judge:
    """Whose doing a difference is. Of a Drive file the ledger knows the name, the folder and the content that Bitport gave
    the copy: what is there instead is somebody's in the new account. Everything else is told by elimination: the last whole
    check did not name it, the old item has not changed since, Bitport has written nothing about it since, and somebody
    works in the account. What is theirs stays theirs while it reads the same. What cannot be told stays a finding, such as
    an item changed in both accounts between two checks, or what was a finding before anybody worked there."""

    def __init__(self, v, service: str, started: str):
        from verification_coverage import VERSION
        self.v, self.db, self.user, self.service, self.seen = v, v.db, v.src_user, service, v.seen
        if service == "drive":
            from drive_engine import lost_settings
            for item, f in self.seen.old_items.items():
                if item not in self.seen.looks and (look := lost_settings(f, {})):
                    self.seen.looks[item] = look
        self.looks = {item: _digest(look) for item, look in self.seen.looks.items()}
        names = self.seen.names if self.seen.names is not None else [list(r) for r in self.db.conn.execute(
            "SELECT source_email, target_email, entity_type FROM identity_map UNION ALL "
            "SELECT source_email, target_email, '' FROM colleague_map UNION ALL "
            "SELECT source_id, target_id, type FROM id_mapping WHERE type='group' ORDER BY 1, 2, 3")]
        self.now = {"at": started[:19], "version": VERSION, "mail": self.seen.mail_at, "names": _digest(names),
                    "looks": self.looks if len(self.looks) <= LOOKS_KEPT else None}
        self.signed_in: dict[str, str] = {}

    def look_back(self) -> None:
        """What was theirs at the last check, what was a finding and the whole check it goes by, and what Bitport wrote since."""
        import verification_repairs
        verification_repairs.ensure(self.db)
        self.last = json.loads(self.db.event_stamp(self.user, f"checked:{self.service}") or "null")
        self.known: dict[str, dict] = {}
        self.named: dict[str, list] = {}
        self.accepted: set[tuple] = set()
        for item, category, detail, state, why, matched in self.db.conn.execute(
                "SELECT item_id, category, detail, state, resolution_reason, matched FROM verification_repair_queue WHERE source_user=? "
                "AND service=? AND category IN ('differences','missing') AND (state<>'RESOLVED' OR resolution_reason IN (?,?))",
                (self.user, self.service, THEIRS, FINE)):
            for d in [GONE] if category == "missing" else [str(d) for d in json.loads(detail).get("diffs") or ()]:
                if state == "RESOLVED":
                    self.known.setdefault(item, {})[self._same(d)] = d
                    if why == FINE:
                        self.accepted.add((item, self._same(d)))
                else:
                    self.named.setdefault(item, []).append((self.about(d), json.loads(matched or "null")))
        whole = [m["at"] for rows in self.named.values() for _, m in rows if m] + ([self.last["at"]] if self.last else [])
        self.written = _written(self.db, self.user, self.service, min(whole, default="9999"))
        self.twice = {item: NO_WAY if NO_WAY in (said or "") else TWICE for item, said in self.db.conn.execute(
            "SELECT item_id, error_message FROM audit_log WHERE source_user=? AND item_type='file_edited_twice'", (self.user,))}

    def about(self, diff: str) -> str:
        """What of its item a difference is about."""
        if self.service != "drive":
            return diff.split(":", 1)[0]
        part = next((part for part, said in _PARTS.items() if diff.startswith(said)), "content")
        return part or diff

    def _same(self, diff: str) -> str:
        return self.about(diff) if self.service == "drive" else diff

    def stays(self, sid: str, diff: str) -> bool:
        """It was theirs at the last check. Not the content of a file that was edited in the old account too since: a
        catch-up noted that, and a person has to choose."""
        return self._same(diff) in self.known.get(sid, ()) and not (self.about(diff) == "content" and sid in self.twice)

    def fine(self, sid: str, diff: str) -> bool:
        """Somebody looked at it and called it fine, which holds against everything else."""
        return self.stays(sid, diff) and (sid, self._same(diff)) in self.accepted

    def _open(self, sid: str, diff: str) -> list:
        """What the open findings about the same thing go by."""
        what = self.about(diff)
        return [m for about, m in self.named.get(sid, ()) if GONE in (what, about) or about == what]

    def in_order(self, item: dict, diff: str) -> dict | None:
        """The last whole check at which this was as it should be."""
        sid = item["source"]
        if rows := [m for m in self._open(sid, diff) if m is not False]:      # False: that check could tell nothing apart
            return None if None in rows else min(rows, key=lambda m: m["at"])
        if not self.last or self.last["looks"] is None or any(i in f"{sid} {item.get('target')}" for i in self.last["unread"]):
            return None
        return {**{k: self.last[k] for k in ("at", "version", "mail", "names")}, "look": self.last["looks"].get(sid)}

    def theirs(self, item: dict, diffs: list) -> list:
        """Those of an item's differences that came by somebody's hand in the new account."""
        sid, scope = item.get("source"), item.get("scope")
        if not sid or sid == item.get("target") or scope in _BITPORTS_DEBT:
            return [d for d in diffs if self.fine(sid, d)]
        by_chance = scope == "drive-comments" and sid in self.seen.sampled
        owed = lambda d: (d.startswith("extra grant") and self._given(item, d)
                          or sid in self.seen.owed and d.startswith(("comment ", "extra target comment", "title", "notes")))
        mine = [d for d in diffs if self.fine(sid, d) or not owed(d) and (self.stays(sid, d) or not (
            d.startswith(_NOT_THEIRS) or OLD_LINK in d or GUEST_SINCE in d or by_chance and not d.startswith("extra target comment"))
            and (self._by_record(item, d) or self._only_there(item, d) and self.at_work()))]
        # Reading an email and editing a file show twice.
        mine += [d for d in diffs if mine and d not in mine and (
            d == "unread state differs" and any("'UNREAD'" in m for m in mine)
            or d.startswith(TIME) and not any(self.about(r) == "content" for r in diffs if r not in mine))]
        return mine

    def _by_record(self, item: dict, diff: str) -> bool:
        """The copy's name, folder or content is not what Bitport gave it, by the ledger. Not so for what was a finding
        before the first whole check: then Bitport had given it something else from the start."""
        sid, tid, what = item["source"], item.get("target"), self.about(diff)
        if self.service != "drive" or what not in ("name", "place", "content") or None in self._open(sid, diff):
            return False
        if what == "content":
            v = self.v._inside(sid, {"differences": [], "errors": []}) or self.v      # who is in the shared drive it lies in
            return sid not in self.twice and bool(copy_edited(
                self.db, v.auth.target_drive(v.tgt_user), lambda fn, write=False: v._x(fn), self.user, sid, tid))
        there = self.seen.new_items.get(tid) or {}
        given = self.db.conn.execute("SELECT source_name, parent_target_id FROM id_mapping WHERE source_user=? AND source_id=? "
                                     "AND target_id=?", (self.user, sid, tid)).fetchone()
        name, folder = given or (None, None)
        other = (name and there.get("name") and there["name"] != name if what == "name" else
                 folder and there.get("parents") and folder not in there["parents"])      # a folder closed to them is not shown
        return bool(other) and self.at_work()      # of an edit the versions tell who made it, of this nothing does

    def _given(self, item: dict, diff: str) -> bool:
        """Access that Bitport gave, to the copy or to a folder above it, and that the old account has ended since: it stays
        named until it is taken away. A catch-up dares that only when Google says that somebody ended it
        (people_left.ended_there), and writes nothing where it does not."""
        kind, who, role = ast.literal_eval(diff.split(": ", 1)[1])
        whom = {"domain": f"domain:{who}", "anyone": "anyone"}.get(kind, who)
        at, above = item.get("target"), []
        while at and at not in above:      # a folder closed to them is not shown: the one Bitport put it in, then
            above.append(at)
            put = self.db.conn.execute("SELECT parent_target_id FROM id_mapping WHERE target_id=?", (at,)).fetchone()
            at = ((self.seen.new_items.get(at) or {}).get("parents") or [put and put[0]])[0]
        return any(key.lower() == f"{old}:{whom}".lower() and said.startswith((f"role={role.split()[0]}", f"{role.split()[0]} on "))
                   for (old,) in self.db.conn.execute(
                       f"SELECT source_id FROM id_mapping WHERE target_id IN ({','.join('?' * len(above))})", above).fetchall()
                   for key, said in self.db.conn.execute(
                       "SELECT item_id, error_message FROM audit_log WHERE item_id>=? AND item_id<? AND status='SUCCESS' "
                       "AND item_type IN ('acl','shared_drive_member') AND error_message IS NOT NULL", (f"{old}:", f"{old};")))

    def _only_there(self, item: dict, diff: str) -> bool:
        """It was in order at a whole check, and nothing else can have made it since."""
        sid, m, what = item["source"], self.in_order(item, diff), self.about(diff)
        if not m or what == "content" and sid in self.twice:
            return False
        if diff in _HANDLED:      # also of an email that came after that check
            return True
        if m["version"] != self.now["version"] or self.written.get(sid, "") > m["at"]:
            return False
        if what == GONE:      # Bitport deletes no copy
            return True
        if diff.startswith(_BY_NAME) and m["names"] != self.now["names"]:
            return False
        if self.service == "gmail":
            return bool(m["mail"] and self.seen.was.get(sid)) and int(self.seen.was[sid]) <= int(m["mail"])
        if m["look"] != self.looks.get(sid):
            return False
        was = self.seen.was.get(sid)
        if was is None and sid in self.seen.old_items:
            was = self._last_change(sid, grant=diff.startswith(("grant missing", "extra grant")))
        if was is None:
            return sid in self.looks      # it has no time of its own, only its look: a label, a calendar, a to-do list
        # Google moves a copy's time to Bitport's own write minutes after it: a time alone is theirs only when it is later.
        if what == TIME and diff.rsplit(" -> ", 1)[-1][:19] <= m["at"]:
            return False
        return was[:19] < (datetime.fromisoformat(m["at"]) - timedelta(minutes=1)).isoformat()      # two clocks: Google's and ours

    def _last_change(self, sid: str, grant: bool) -> str:
        """When an old Drive item last changed. Who may open it changes with the folders above it, and that moves only
        theirs. "9999" where it cannot be told: a file put back to an older version, and who may open what lies in a folder
        that its owner is not shown."""
        above, at = [], sid
        while at in self.seen.old_items and self.seen.old_items[at] not in above:
            above.append(self.seen.old_items[at])
            at = (above[-1].get("parents") or [None])[0]
        item, top = above[0], above[-1]
        if not item.get("modifiedTime") or item["modifiedTime"][:19] < (self.v.carried(sid) or "")[:19]:
            return "9999"
        if not grant:
            return item["modifiedTime"]
        if not (top.get("driveId") or top.get("id") == self.seen.old_items.get("root", {}).get("id")):
            return "9999"
        return max(f.get("modifiedTime") or "" for f in above)

    def at_work(self) -> bool:
        """Somebody works in this person's new account. No answer is no yes."""
        who, first = self.v.mail_user if self.service == "gmail" else self.v.tgt_user, _first_item(self.db, self.user)
        return bool(first) and signed_in_since(self.v.auth, who, first, self.signed_in) and self.signed_in[who] != "9999"


def _written(db, source_user: str, service: str, since: str) -> dict[str, str]:
    """{item: when Bitport last wrote about it, or first had its copy}, as far as that was after `since`. Of a meeting
    for anybody: what is written to the organizer's copy reaches the guests'."""
    out: dict[str, str] = {}
    whose = "(source_user=? OR item_type='event')" if service == "calendar" else "source_user=?"
    for sql in (
            f"SELECT item_id, item_type, MAX(timestamp) FROM audit_log WHERE {whose} AND substr(timestamp,1,19)>? "
            "AND status NOT LIKE 'SKIPPED%' AND status NOT LIKE 'OWED%' GROUP BY item_id, item_type",
            "SELECT source_id, type, created_at FROM id_mapping WHERE source_user=? AND substr(created_at,1,19)>?",
            "SELECT event_key, 'event', updated FROM event_stamps WHERE source_user=? AND substr(updated,1,19)>? "
            "AND event_key LIKE 'drive-write:%'",
            "SELECT item_id, service, checked_at FROM finding_repair_actions WHERE source_user=? AND substr(checked_at,1,19)>?"):
        try:
            rows = db.conn.execute(sql, (source_user, since)).fetchall()
        except sqlite3.OperationalError:      # no repair yet: no table
            continue
        for key, kind, at in rows:      # "<calendar>::<event>"; "<file>:<who>", "<file>::<comment>", "<calendar>:<who>"
            item = key.rsplit(":", 1)[-1] if kind in ("event", "subscription") else key.split(":", 1)[0]
            out[item] = max(out.get(item, ""), at[:19])
    return out
