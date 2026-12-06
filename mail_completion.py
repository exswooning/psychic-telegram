"""Cheap mailbox accounting. Counts never certify message content or resolve findings."""
from __future__ import annotations

import json


def full_mail_check(settings) -> bool:
    # An explicit full verification remains available independently of migration.
    mode = getattr(settings, "mail_completion_check", "counts")
    if mode not in ("counts", "full"):
        raise ValueError("MAIL_COMPLETION_CHECK must be counts or full")
    return mode == "full"


# A count verdict that means this mailbox is delivered (the welcome mail and repeated Message-IDs are explained, not missing).
OK_VERDICTS = ("COUNTS_MATCH", "TARGET_HAS_EXTRAS_WELCOME", "SOURCE_DUPLICATES")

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


def _duplicate_message_ids(make_gmail, workers: int = 8) -> int:
    """Live source messages whose Message-ID another one already has. Google's import keeps one of each, so the
    target reads short by exactly this (a. -> b., 4 Dec 2026: c04, p031, p067, p194 and 15 hidden behind welcome mail)."""
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from resilience import retry_on_google_error
    local = threading.local()

    def header(i):
        if not hasattr(local, "g"):
            local.g = make_gmail()      # a client is not thread-safe
        m = retry_on_google_error(max_retries=6)(lambda: local.g.users().messages().get(
            userId="me", id=i, format="metadata", metadataHeaders=["Message-ID"]).execute())()
        return next((h["value"].strip() for h in (m.get("payload") or {}).get("headers", [])
                     if h["name"].lower() == "message-id"), None)

    with ThreadPoolExecutor(workers) as pool:
        mids = [m for m in pool.map(header, _list_ids(make_gmail())) if m]
    return len(mids) - len(set(mids))


def compare_mail_counts(auth, db, settings, progress=print, source_users=()):
    """Two profile reads per mapped user (plus one metadata read per source message when a gap needs explaining);
    never fetch message bodies or modify mail.

    Absolute totals include drafts/spam/trash and existing target mail. Extras
    are reported, not silently subtracted: equal counts can still hide gaps.
    """
    from db import utc_now
    from resilience import retry_on_google_error
    out = {"scope": "mailbox counts only; not 1:1 content, labels or identity verification",
           "checkedAt": utc_now(), "users": [], "blocked": 0}
    for row in db.all_identities():
        if row["entity_type"] != "user":
            continue
        source, target = row["source_email"], row["target_email"]
        if source_users and source not in source_users:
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
                    d = _duplicate_message_ids(lambda: auth.source_gmail(source))
                    if d and t - s == welcome - d:
                        item.update(verdict="SOURCE_DUPLICATES",
                                    note=f"{d} source message(s) repeat another's Message-ID; Google's import keeps one of each"
                                         + (f"; {welcome} extra = welcome mail" if welcome else ""))
            if item["verdict"] not in ("COUNTS_MATCH", "TARGET_HAS_EXTRAS_WELCOME", "SOURCE_DUPLICATES"):
                out["blocked"] += 1
        except Exception as exc:  # missing access is unknown, never zero
            item.update(verdict="UNKNOWN", error=str(exc)[:200])
            out["blocked"] += 1
        out["users"].append(item)
        progress("Mail count comparison: " + json.dumps(item))
    if not out["users"]:
        raise ValueError("No mapped mailbox users to compare")
    with db.write() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS mail_count_checks "
                     "(checked_at TEXT NOT NULL, report TEXT NOT NULL)")
        conn.execute("INSERT INTO mail_count_checks VALUES (?,?)",
                     (out["checkedAt"], json.dumps(out)))
    return out
