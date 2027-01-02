"""Has somebody started working in this new account?

From that day a difference from the old account is as likely their own work as a copying fault, and Bitport used to
undo it: a catch-up made a deleted label, contact or task list again, gave removed access back and wrote an old edit
over a new one; the repair after a check marked read mail unread and put archived mail back in the inbox (lesson 210).
So catch-ups and automatic repairs then only add what never arrived (`keep_deletions`). A full run, and a repair an
operator asks for, still put everything back."""
from __future__ import annotations

import copy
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
    """The account was signed in to after its first item arrived (setup's own admin sign-in comes before that;
    the mail import's comes after, so an admin nearly always counts as in use).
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
    """`asked`: the answers so far, {account: its last sign-in}, for a caller with the same people many times."""
    asked = {} if asked is None else asked
    if target_user not in asked:
        try:
            asked[target_user] = auth.directory("target").users().get(
                userKey=target_user, fields="lastLoginTime").execute().get("lastLoginTime") or ""
        except Exception as exc:      # noqa: BLE001
            log.warning("could not read when %s last signed in; treated as in use: %s", target_user, exc)
            asked[target_user] = "9999"
    return asked[target_user][:19] > since[:19]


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
