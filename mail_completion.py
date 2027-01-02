"""Cheap mailbox accounting. Counts never certify message content or resolve findings."""
from __future__ import annotations

import json
import os


def full_mail_check(settings) -> bool:
    # An explicit full verification remains available independently of migration.
    mode = getattr(settings, "mail_completion_check", "counts")
    if mode not in ("counts", "full"):
        raise ValueError("MAIL_COMPLETION_CHECK must be counts or full")
    return mode == "full"


# A count verdict that means this mailbox is delivered (the welcome mail and repeated Message-IDs are explained, not missing).
OK_VERDICTS = ("COUNTS_MATCH", "TARGET_HAS_EXTRAS_WELCOME", "SOURCE_DUPLICATES", "REPAIRED_MISSING")

WELCOME = "from:mail-noreply@google.com"


def _list_ids(gmail, query=None) -> list[str]:
    """Live (not Spam, not Trash) messages matching `query`: the same population Gmail's messagesTotal counts."""
    from resilience import retry_on_google_error
    ids, token = [], None
    while True:
        r = retry_on_google_error(max_retries=3)(lambda t=token: gmail.users().messages().list(
            userId="me", q=query, maxResults=500, pageToken=t).execute())()
        ids += [m["id"] for m in r.get("messages", [])]
        token = r.get("nextPageToken")
        if not token:
            return ids


def _sender_count(gmail, query: str) -> int:
    return len(_list_ids(gmail, query))


DUP_SCAN_MAX = 50_000   # one metadata read per source message; above this a gap stays unexplained


def _message_ids(make_gmail, workers: int = 8) -> dict[str, str | None]:
    """{Gmail id: Message-ID header} for every live message in a mailbox: one metadata read each (bodies are never fetched)."""
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from resilience import retry_on_google_error
    local = threading.local()

    def header(i):
        if not hasattr(local, "g"):
            local.g = make_gmail()      # a client is not thread-safe
        m = retry_on_google_error(max_retries=6)(lambda: local.g.users().messages().get(
            userId="me", id=i, format="metadata", metadataHeaders=["Message-ID"]).execute())()
        if "DRAFT" in (m.get("labelIds") or []):
            # A draft is copied by the drafts pass, and Google gives the copy a new Message-ID: read as unknown, never
            # missing (creative@designzgenius: all 9 "missing" were drafts, 18 Dec 2026).
            return None
        return next((h["value"].strip() for h in (m.get("payload") or {}).get("headers", [])
                     if h["name"].lower() == "message-id"), None)

    ids = _list_ids(make_gmail())
    with ThreadPoolExecutor(workers) as pool:
        return dict(zip(ids, pool.map(header, ids)))


def missing_by_message_id(source: dict[str, str | None], target: dict[str, str | None]) -> list[str]:
    """Source messages whose Message-ID is on no target message (a repeated one counts once: the import keeps one of each).
    A message with no Message-ID cannot be matched and is never called missing."""
    have = {m for m in target.values() if m}
    seen: set[str] = set()
    out = []
    for gid, mid in source.items():
        if not mid or mid in have or mid in seen:
            continue
        seen.add(mid)
        out.append(gid)
    return out


def _repair_missing(auth, db, settings, source: str, ids: list[str]) -> dict:
    """Copy these source messages to the target by the engine's own missing-mail recovery (source read-only, target written, each
    message compared as it lands). Small by design: the engine never moves bulk mail -- the DMS does."""
    import copy
    import repair
    st = copy.copy(settings)
    st.source_read_only = True
    report = {"users": {source: {"gmail": {"notCopied": [{"id": i, "type": "message", "status": "UNMAPPED_SOURCE"} for i in ids]}}}}
    return repair.repair_verified_missing_mail(auth, db, st, report, apply=True, lost_by_dms=True)


def _copy_missing(item, miss, sids, auth, db, settings, source, target, repair_max, count) -> None:
    """Name the missing messages; when there are at most `repair_max`, copy them and read the target by Message-ID again.
    Every failed copy keeps its error (`copyErrors`): "a repair copied 6: still short" said nothing about why."""
    item.update(missingCount=len(miss), missing=miss[:50])
    if len(miss) > repair_max:
        if repair_max:
            item["note"] = (f"{len(miss)} missing: more than this check copies ({repair_max}, MAIL_GAP_REPAIR_MAX); "
                            "left for the import, or for a final run")
        return
    got = _repair_missing(auth, db, settings, source, miss)
    left = missing_by_message_id(sids, _message_ids(lambda: auth.target_gmail(target)))
    t2 = count(auth.target_gmail(target))
    item["targetMessages"], item["difference"] = t2, t2 - item["sourceMessages"]
    if got.get("errors"):
        item["copyErrors"] = [str(e)[:300] for e in got["errors"]][:20]
    if not left:
        item.update(verdict="REPAIRED_MISSING", repaired=got.get("mapped", 0), missingCount=0, missing=[],
                    note=f"{len(miss)} message(s) missing by Message-ID were copied from the source "
                         f"({got.get('mapped', 0)} landed)")
    else:
        item.update(missingCount=len(left), missing=left[:50],
                    note=f"{len(miss)} missing; a repair copied {got.get('mapped', 0)}, {len(left)} still missing"
                         + (f": {item['copyErrors'][0]}" if item.get("copyErrors") else ""))


def compare_mail_counts(auth, db, settings, progress=print, source_users=(), repair_max: int = 0,
                        by_id: bool | None = None):
    """Two profile reads per mapped user (plus one metadata read per source message when a gap needs explaining);
    never fetch message bodies. Writes nothing, except: a mailbox still short after the welcome mail and repeated Message-IDs
    is read against the target by Message-ID, the really-missing messages are NAMED (`missing`), and when there are at most
    `repair_max` of them (0 = never) they are copied by the engine's missing-mail recovery and counted again.

    Absolute totals include drafts/spam/trash and existing target mail. Extras
    are reported, not silently subtracted: equal counts can still hide gaps.
    """
    from db import mail_account, not_there, utc_now
    from resilience import retry_on_google_error
    off = not_there(db.conn, *source_users if len(source_users) == 1 else ())
    if by_id is None:
        by_id = os.getenv("MAIL_CHECK_BY_ID", "1") != "0"
    out = {"scope": "mailbox counts only; not 1:1 content, labels or identity verification",
           "checkedAt": utc_now(), "users": [], "blocked": 0}
    for row in db.all_identities():
        if row["entity_type"] != "user":
            continue
        source = row["source_email"]
        target = mail_account(db, source, row["target_email"])      # a split person's mail account (User map)
        if source_users and source not in source_users:
            continue
        if (source, "gmail") in off:      # no mailbox there (any more): what the last count said stands (lesson 316)
            continue
        if (source.rsplit("@", 1)[-1].lower() != settings.source_domain.lower()
                or target.rsplit("@", 1)[-1].lower() != settings.target_domain.lower()):
            raise ValueError("Mail count identity is outside the configured tenant pair")
        item = {"source": source, "target": target}
        try:
            def count(api):
                value = retry_on_google_error(max_retries=3)(
                    lambda: api.users().getProfile(userId="me").execute())().get("messagesTotal")
                if type(value) is not int or value < 0:
                    raise ValueError("Mailbox message count is unavailable")
                return value
            s, t = count(auth.source_gmail(source)), count(auth.target_gmail(target))
            item.update(sourceMessages=s, targetMessages=t, difference=t-s,
                        verdict="COUNTS_MATCH" if s == t else "TARGET_HAS_EXTRAS" if t > s else "TARGET_SHORT")
            sids = None
            if t != s:
                # A newly created account already holds Google's own welcome mail, and the DMS then brings the source's copies
                # across: +2 on every new account (p119, p177, a. -> b., 2 Dec 2026: 4 blocked exits for 259 new mailboxes).
                # Only an excess that IS that welcome mail is explained; any other extra still blocks.
                tw = _sender_count(auth.target_gmail(target), WELCOME)
                sw = _sender_count(auth.source_gmail(source), WELCOME)
                welcome = max(tw - sw, 0)
                if welcome and t - s == welcome:
                    item.update(verdict="TARGET_HAS_EXTRAS_WELCOME",
                                note=f"{t - s} extra = the target account's own Google welcome mail ({tw} there, {sw} on the source)")
                elif t - s < welcome and s <= DUP_SCAN_MAX:
                    # Short once the welcome mail is counted: explained only if exactly the source's repeated Message-IDs.
                    sids = _message_ids(lambda: auth.source_gmail(source))
                    mids = [m for m in sids.values() if m]
                    d = len(mids) - len(set(mids))
                    if d and t - s == welcome - d:
                        item.update(verdict="SOURCE_DUPLICATES", duplicates=d,
                                    note=f"{d} source message(s) repeat another's Message-ID; Google's import keeps one of each"
                                         + (f"; {welcome} extra = welcome mail" if welcome else ""))
                    else:
                        # Not the welcome mail and not repeats: read the target by Message-ID and name what is really missing.
                        miss = missing_by_message_id(sids, _message_ids(lambda: auth.target_gmail(target)))
                        if miss:
                            _copy_missing(item, miss, sids, auth, db, settings, source, target, repair_max, count)
            # Totals can hide a gap: equal-sized gaps and extras cancel out (info@designzgenius: 128 missing behind
            # SOURCE_DUPLICATES, then COUNTS_MATCH, 17-18 Dec 2026; lesson 81). Within the scan limit every mailbox the
            # totals call fine is read by Message-ID too. MAIL_CHECK_BY_ID=0 goes back to totals alone.
            if (by_id and s <= DUP_SCAN_MAX and "missingCount" not in item
                    and item["verdict"] in ("COUNTS_MATCH", "TARGET_HAS_EXTRAS", "TARGET_HAS_EXTRAS_WELCOME", "SOURCE_DUPLICATES")):
                if sids is None:
                    sids = _message_ids(lambda: auth.source_gmail(source))
                miss = missing_by_message_id(sids, _message_ids(lambda: auth.target_gmail(target)))
                if miss:
                    item.update(countVerdict=item["verdict"], verdict="TARGET_MISSING",
                                note=f"the totals read {item['verdict']}, but {len(miss)} source message(s) are on no target "
                                     "message by Message-ID")
                    _copy_missing(item, miss, sids, auth, db, settings, source, target, repair_max, count)
            elif by_id and s > DUP_SCAN_MAX and item["verdict"] in OK_VERDICTS:
                # Said, not silent: equal totals can hide equal gaps and extras, and this one was judged by totals only.
                item["note"] = ((item["note"] + "; ") if item.get("note") else "") + (
                    f"totals only: over {DUP_SCAN_MAX:,} messages, not read by Message-ID (the 1:1 check does)")
            if item["verdict"] not in OK_VERDICTS:
                out["blocked"] += 1
        except Exception as exc:  # missing access is unknown, never zero
            item.update(verdict="UNKNOWN", error=str(exc)[:200])
            out["blocked"] += 1
        out["users"].append(item)
        progress("Mail count comparison: " + json.dumps(item))
    if not out["users"]:
        if off:
            return out
        raise ValueError("No mapped mailbox users to compare")
    with db.write() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS mail_count_checks "
                     "(checked_at TEXT NOT NULL, report TEXT NOT NULL)")
        conn.execute("INSERT INTO mail_count_checks VALUES (?,?)",
                     (out["checkedAt"], json.dumps(out)))
    return out
