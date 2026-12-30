"""Has somebody started working in this new account?

From that day a difference from the old account is as likely their own work as a copying fault, and Bitport used to
undo it: a catch-up made a deleted label, contact or task list again, gave removed access back and wrote an old edit
over a new one; the repair after a check marked read mail unread and put archived mail back in the inbox (lesson 210).
So catch-ups and automatic repairs then only add what never arrived (`keep_deletions`). A full run, and a repair an
operator asks for, still put everything back."""
from __future__ import annotations

import copy
import logging
from datetime import datetime, timedelta

log = logging.getLogger(__name__)


def in_use(auth, db, source_user: str, target_user: str) -> bool:
    """The account was signed in to after its first item arrived (setup's own admin sign-in comes before that;
    the mail import's comes after, so an admin nearly always counts as in use).
    An answer Google does not give counts as in use: a named difference is better than somebody's work undone."""
    if auth is None:
        return False
    first = db.conn.execute("SELECT MIN(created_at) FROM id_mapping WHERE source_user=?", (source_user,)).fetchone()[0]
    if not first:
        return False
    try:
        seen = auth.directory("target").users().get(
            userKey=target_user, fields="lastLoginTime").execute().get("lastLoginTime") or ""
    except Exception as exc:      # noqa: BLE001
        log.warning("[%s] could not read when %s last signed in; treated as in use: %s", source_user, target_user, exc)
        return True
    return seen[:19] > first[:19]


def edited_there(db, source_user: str, source_id: str, kind: str, updated: str | None) -> bool:
    """The copy changed over an hour after Bitport last wrote it (its photo and groups follow within the hour)."""
    row = db.get_audit(source_user, source_id, kind)
    if not row or not updated:
        return False
    wrote = datetime.fromisoformat(row["timestamp"][:19]) + timedelta(hours=1)
    return updated[:19] > wrote.isoformat()


def careful(settings):
    """These settings, for a person whose new account is in use."""
    out = copy.copy(settings)
    out.keep_deletions = True
    return out


def only_never_arrived(per: dict) -> dict:
    """A check's findings without what the person may have done themselves: what is left is only what never came."""
    out = copy.deepcopy(per)
    for result in out.values():
        for category in ("differences", "missing", "duplicates"):
            if result.get(category):
                result[category] = []
        if (result.get("sharing") or {}).get("external"):
            result["sharing"]["external"] = {}
        if result.get("errors"):      # a task list they deleted reads as a 404
            result["errors"] = [e for e in result["errors"] if not ("task list" in str(e) and "404" in str(e))]
    return out


def keeps(settings) -> bool:
    return bool(getattr(settings, "keep_deletions", False))
