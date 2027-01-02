"""An email without a Message-ID: whether its copy is in the new mailbox already, told by everything that is in it."""

from __future__ import annotations

import base64
import email
import hashlib
import json
import threading
from email.parser import BytesHeaderParser
from email.utils import parsedate_to_datetime

_ALIKE = tuple(threading.Lock() for _ in range(64))


def fingerprint(raw, missing_id=True):
    from verify_sample import VOLATILE_HEADERS

    message = email.message_from_bytes(raw)

    def node(part, root=False):
        ignore = set(VOLATILE_HEADERS)
        if missing_id and root:
            ignore.add("message-id")
        # Encoding and multipart boundaries can be assigned by Gmail; retain
        # all semantic MIME headers and compare every individual attachment.
        ignore.update({"content-transfer-encoding", "content-type"})
        headers = {}
        for key, value in part.items():
            if key.lower() not in ignore:
                headers.setdefault(key.lower(), []).append(" ".join(str(value).split()))
        params = sorted(
            (str(k).lower(), str(v))
            for k, v in (part.get_params() or [])[1:]
            if str(k).lower() != "boundary"
        )
        children = part.get_payload() if part.is_multipart() else None
        payload = (
            [node(p) for p in children]
            if isinstance(children, list)
            else hashlib.sha256(part.get_payload(decode=True) or b"").hexdigest()
        )
        return [headers, part.get_content_type(), params, payload]

    return hashlib.sha256(
        json.dumps(node(message, True), sort_keys=True).encode()
    ).hexdigest()


def _decoded(raw: str) -> bytes:
    return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))


def alike(gm, raw: str):
    """Held while such an email is looked for, put in and recorded: two that are the same to the letter (told by their date)
    go one after the other. Side by side, one took the copy the other had brought a moment before, and only one of the two
    arrived (lesson 324)."""
    return _ALIKE[hash((gm.target_user, str(BytesHeaderParser().parsebytes(_decoded(raw))["Date"]))) % len(_ALIKE)]


def landed(gm, sid, raw: str) -> str | None:
    """The copy an earlier try brought without its answer arriving; None where there is none. It is this email's from then on,
    so of two emails that are the same to the letter each keeps one (`alike`). Until lesson 312 such an email was put in once
    and, after any fault at Google, never again."""
    found = _unclaimed(gm, _decoded(raw))
    if found:
        gm.db.record_mapping(gm.source_user, sid, found, "message")
    return found


def _unclaimed(gm, data: bytes) -> str | None:
    """A message of the new mailbox that is this one and that no email has as its copy."""
    from verification_reads import gmail_raw
    from verify_sample import _stop_check

    digest = fingerprint(data)
    try:      # a copy bears the day of its own date; without a date, the day it was brought
        day = int(parsedate_to_datetime(email.message_from_bytes(data)["Date"]).timestamp())
        q = f"after:{day - 86400} before:{day + 86400}"
    except (TypeError, ValueError):
        q = None
    token, seen = None, set()
    while True:
        _stop_check()
        gm.limiter.acquire()
        page = gm._retry(lambda: gm.tgt.users().messages().list(
            userId="me", q=q, maxResults=500, includeSpamTrash=True, pageToken=token).execute())
        for ref in page.get("messages", []):
            if gm.db.conn.execute("SELECT 1 FROM id_mapping WHERE target_id=? AND type='message'", (ref["id"],)).fetchone():
                continue
            there, meta = gmail_raw(gm.tgt, ref["id"], lambda fn: gm._retry(fn))
            if not {"DRAFT", "CHAT"} & set(meta.get("labelIds") or []) and fingerprint(there) == digest:
                return ref["id"]
        token = page.get("nextPageToken")
        if not token:
            return None
        if token in seen:
            raise RuntimeError("Incomplete destination inventory: repeated page token")
        seen.add(token)
