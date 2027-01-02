"""
gmail_engine.py
================
Module 4a: Gmail ingestion via `messages.insert`.

Why `insert`, not `import`
--------------------------
`messages.import` runs the message through the delivery pipeline: spam
classification, filters, forwarding rules. Legitimate five-year-old mail lands
in Spam and every user filter fires thousands of times. `insert` writes
directly to the mailbox. Combined with `internalDateSource='dateHeader'`,
original timestamps are preserved instead of every message appearing to have
arrived on migration day. Read/unread state needs no special handling — Gmail
models unread as the `UNREAD` label, so copying the label set carries it
across automatically.
"""

from __future__ import annotations

import failpoints
import base64
import contextlib
import html
import json
import sys
import time
import logging
import os
import concurrent.futures as futures
import threading
import re
import uuid

from google.auth.exceptions import RefreshError
from googleapiclient.http import MediaFileUpload, MediaIoBaseUpload  # noqa: F401

from account_in_use import follows, keeps
from config import (DEFERRED_TO_DMS, DELIVERED_BY_DMS, GMAIL_RECOVERY_AMBIGUOUS,
                    GMAIL_RECOVERY_DIFFERENT, OWED_GRANT, Settings)
from sample_budget import Budget
from pagination import next_page_token
from people_left import ended_there
from link_rewrite import rewrite_raw
from verification_reads import error_detail, status_of, until_gone
from resilience import (PermanentAPIError, RateLimiter, TransportExhausted,
                        retry_on_google_error, shutdown_requested)

# An un-granted scope surfaces as a RefreshError at token-mint time, not as an
# HttpError, so the retry decorator never sees it. Optional passes catch it so
# a missing grant degrades to "this one feature is skipped" instead of failing
# the user's entire migration.
OPTIONAL_PASS_ERRORS = (PermanentAPIError, RuntimeError, RefreshError)

log = logging.getLogger(__name__)

# Split mail's candidate searches, run separately (ids only) and unioned, so a report
# can say what each form found. Gmail search is not proof of coverage: a link Gmail did
# not index is missed, which is why every full run also re-reads the messages this
# ledger already proved link-bearing and reports any the searches did not name.
LINK_SEARCHES = ("has:drive", "has:document", "has:spreadsheet", "has:presentation",
                 '"drive.google.com"', '"docs.google.com"',
                 # text attachments are read by the classifier, and a forwarded .eml blocks
                 "filename:txt", "filename:htm", "filename:html", "filename:csv",
                 "filename:ics", "filename:eml")
NOT_A_CANDIDATE = ("not named by Gmail's link search, so its body was not read; "
                   "awaiting verified DMS delivery")

SYSTEM_LABELS = {
    "INBOX", "SENT", "DRAFT", "SPAM", "TRASH", "UNREAD", "STARRED",
    "IMPORTANT", "CHAT", "CATEGORY_PERSONAL", "CATEGORY_SOCIAL",
    "CATEGORY_PROMOTIONS", "CATEGORY_UPDATES", "CATEGORY_FORUMS",
}
# Gmail's coloured "superstars": shown in the Gmail UI, but no API can apply them, so a
# copy never carries one and no label map can hold one. Not a user label to map.
SUPERSTARS = {"YELLOW_STAR", "ORANGE_STAR", "RED_STAR", "PURPLE_STAR", "BLUE_STAR", "GREEN_STAR",
              "RED_BANG", "ORANGE_GUILLEMET", "YELLOW_BANG", "GREEN_CHECK", "BLUE_INFO",
              "PURPLE_QUESTION"}


def label_shown(label: dict) -> dict:
    """Whether a label stands in the list on the left, and on the emails themselves. Every label was made visible until
    lesson 265, also those the person had hidden. Google leaves out what was never chosen."""
    return {"labelListVisibility": label.get("labelListVisibility") or "labelShow",
            "messageListVisibility": label.get("messageListVisibility") or "show"}


# Gmail's simple (non-resumable) upload path tops out at 5 MB.
LARGE_MESSAGE_THRESHOLD = 5 * 1024 * 1024
# Gmail's signature limit; an embedded (data:) image is what pushes one over it.
SIGNATURE_MAX_CHARS = 10_000
_DATA_IMG = re.compile(r"<img\b[^>]*\bsrc\s*=\s*[\"']?data:[^>]*>", re.I)
# The message pool needs to serialize deliveries within a conversation, but
# retaining one lock per conversation makes memory grow with mailbox history.
# Stripes bound that state; unrelated conversations may occasionally serialize.
CONVERSATION_LOCK_STRIPES = 256


def _seen(text: str) -> list:
    """A signature as a person sees it: its words and how many pictures. Gmail tidies the HTML it is given, so the
    code alone cannot say whether someone has changed it since. (A change of colour or font only does not show.)"""
    return [" ".join(html.unescape(re.sub(r"<[^>]*>", " ", text)).split()), text.lower().count("<img")]


def _small_upload(raw_b64: str):
    """A message under 5 MB as its own bytes (message/rfc822), not base64 text inside JSON: a quarter fewer bytes on
    a line whose upload is the limit (0.9 MB/s on the box). None when it must still go as `raw` in the body: the
    switch is off (GMAIL_RAW_UPLOAD=0), or the bytes are not ASCII -- googleapiclient's one-shot multipart upload
    cannot carry those ("'ascii' codec can't encode", the seeder's first raw upload, 17 Nov 2026)."""
    if os.getenv("GMAIL_RAW_UPLOAD", "1").lower() in ("0", "false", "no"):
        return None
    data = base64.urlsafe_b64decode(raw_b64 + "=" * (-len(raw_b64) % 4))
    if not data.isascii():
        return None
    import io
    return MediaIoBaseUpload(io.BytesIO(data), mimetype="message/rfc822", resumable=False)


def _ascii_headers(raw_b64: str) -> str:
    """A draft's raw message with every non-ASCII header value written as an RFC 2047 encoded word.

    drafts.create reads each raw 8-bit header byte as Latin-1 and stores its UTF-8, so a subject
    with a real UTF-8 em dash comes back as mojibake -- and comes back as MORE mojibake each time
    it is copied. Found by opening a migrated draft: its subject was one layer worse than the
    source's, which the seeder's own draft creation had already damaged the same way. An encoded
    word survives untouched, and reads back as the same text.

    A header block that is already ASCII -- Gmail's own drafts always are -- is returned as it
    came, byte for byte. Only the headers that are actually damaged in transit are rewritten,
    and the body is never touched.
    """
    import email.message
    import email.policy

    raw = base64.urlsafe_b64decode(raw_b64 + "=" * (-len(raw_b64) % 4))
    head, sep, body = raw.partition(b"\r\n\r\n")
    if not sep or head.isascii():
        return raw_b64
    logical: list[bytes] = []
    for line in head.split(b"\r\n"):
        if line[:1] in (b" ", b"\t") and logical:
            logical[-1] += b"\r\n" + line          # a folded continuation belongs to its header
        else:
            logical.append(line)
    out = []
    for h in logical:
        name, colon, value = h.partition(b":")
        if h.isascii() or not colon or not re.fullmatch(rb"[!-9;-~]+", name):
            out.append(h)
            continue
        try:
            text = value.decode("utf-8")
        except UnicodeDecodeError:
            text = value.decode("latin-1")          # never lose bytes over a guess about their encoding
        msg = email.message.EmailMessage(policy=email.policy.SMTP)
        msg[name.decode("ascii")] = " ".join(text.split())
        out.append(msg.as_bytes().split(b"\r\n\r\n")[0].rstrip(b"\r\n"))
    return base64.urlsafe_b64encode(b"\r\n".join(out) + sep + body).decode("ascii")


class GmailMigrator:
    # Unlimited by default, and shared: an unlimited Budget never changes, so this is
    # safe for every instance -- including ones built without __init__ (tests do).
    # __init__ replaces it with the run's own when a sample is asked for.
    budget = Budget(None)
    gone = ""      # verification_reads.until_gone

    def __init__(self, auth, db, settings: Settings, source_user: str, target_user: str):
        # A person split on the User map: mail goes to its own account. A tool that hands any other
        # mailbox here (one that knows only the one target per person) is refused by name, never guessed.
        overrides = getattr(db, "mail_overrides", dict)()
        mail_to = overrides.get((source_user or "").lower()) if isinstance(overrides, dict) else None
        if isinstance(mail_to, str) and mail_to.lower() != (target_user or "").lower():
            raise RuntimeError(f"{source_user}'s mail goes to {mail_to} (User map), not {target_user}; "
                               "this tool does not handle a person split by service yet")
        self.budget = Budget(getattr(settings, "sample_limit", None))
        self.auth = auth
        self.db = db
        self.settings = settings
        self.source_user = source_user
        self.target_user = target_user
        # NOT captured -- see the `src`/`tgt` properties below. The
        # overrides exist so a test can still inject a double, exactly as
        # drive_engine.py does for the same reason.
        self._src_override = None
        self._tgt_override = None
        self._stats_lock = threading.Lock()
        self._scan_lock = threading.Lock()
        self._link_scan: dict = {}
        self._conv_locks = tuple(threading.Lock() for _ in range(CONVERSATION_LOCK_STRIPES))
        self.limiter = RateLimiter(settings.per_user_qps)
        self.scan_limiter = RateLimiter(getattr(settings, "mail_scan_qps", settings.per_user_qps))
        self.stats = {
            "inserted": 0, "failed": 0, "skipped": 0,
            "drafts_inserted": 0, "drafts_updated": 0, "drafts_failed": 0, "drafts_skipped": 0,
            "filters_inserted": 0, "filters_failed": 0, "filters_skipped": 0,
            "links_rewritten": 0,
        }
        # source file id -> target id, for rewrite_drive_links. Bounded by the
        # number of distinct files the mail actually links to, which is small
        # and heavily repeated (one document linked across a whole thread),
        # so this turns a per-link query into a per-file one.
        self._link_map: dict[str, str | None] = {}
        self._thread_purge = threading.local()       # _replace_dms_copy's full-mail client, per thread

    # -- API clients ------------------------------------------------------
    #
    # Resolved per access, never held on the instance, for the same reason
    # drive_engine.py's own `src` property documents: `httplib2.Http` is not
    # thread-safe, AuthManager._service caches one per thread, and capturing
    # the result in __init__ pins every worker to the constructing thread's
    # socket. That corrupts glibc's heap -- SIGABRT, "free(): invalid next
    # size (normal)", no Python traceback. It cost nothing while this ran
    # serially; `mail_workers` above 1 makes it fatal.
    @property
    def src(self):
        return self._src_override or self.auth.source_gmail(self.source_user)

    @src.setter
    def src(self, value):
        self._src_override = value

    @property
    def tgt(self):
        return self._tgt_override or self.auth.target_gmail(self.target_user)

    @tgt.setter
    def tgt(self, value):
        self._tgt_override = value

    def _drive_link_target(self, source_id: str) -> str | None:
        """Where a source Drive id ended up, whoever owned it."""
        try:
            return self._link_map[source_id]
        except KeyError:
            hit = self.db.target_for_source_id(source_id)
            self._link_map[source_id] = hit
            return hit

    def _bump(self, key: str, n: int = 1) -> None:
        with self._stats_lock:
            self.stats[key] += n
        import progress
        progress.tick(self.source_user, "gmail", n)      # the heartbeat oversight's stall check reads

    def _retry(self, fn, before_retry=None, label=None):
        with until_gone(self, "gmail"):
            return retry_on_google_error(
                max_retries=self.settings.max_retries,
                base_delay=self.settings.base_backoff,
                max_delay=self.settings.max_backoff,
                before_retry=before_retry,
                label=label or "gmail",
            )(fn)()

    # -- labels: created parent-first so 'Clients/Acme/2024' resolves ----------
    def sync_labels(self) -> None:
        existing_map = self.db.get_label_map(self.source_user)
        src_labels = self._retry(
            lambda: self.src.users().labels().list(userId="me").execute()
        ).get("labels", [])
        user_labels = [l for l in src_labels if l.get("type") == "user"]
        # Fewer '/' separators first, so a parent is always created before its child.
        user_labels.sort(key=lambda l: l["name"].count("/"))

        tgt_labels = self._retry(
            lambda: self.tgt.users().labels().list(userId="me").execute()
        ).get("labels", [])
        by_name = {l["name"]: l["id"] for l in tgt_labels}

        # Drop mappings whose target label no longer exists.
        #
        # label_map records a target label id, and nothing ever checked that
        # the label was still there. When a target account is deleted and
        # recreated -- which is what happened to all 200 accounts on
        # 2026-08-21 -- the recreated mailbox has entirely different label
        # ids, so every mapping points at a label in the deleted account.
        # _map_label_ids then hands those dead ids to messages.insert and
        # Gmail rejects the whole message with "Invalid label": 32,967
        # messages lost that way in one run, all of them retryable, none of
        # them reported as a label problem.
        #
        # Checked here rather than repaired by a migration tool elsewhere,
        # because this is the one place that already holds both sides of the
        # mapping and is about to rely on it.
        live_ids = {l["id"] for l in tgt_labels}
        stale = [sid for sid, tid in existing_map.items() if tid not in live_ids]
        self._removed_labels = set(stale) if keeps(self.settings) else set()
        if stale and not self._removed_labels:
            log.warning(
                "[%s] %d of %d label mapping(s) point at labels that no "
                "longer exist on the target -- remapping. Left alone, every "
                "message carrying one is rejected as \"Invalid label\".",
                self.source_user, len(stale), len(existing_map))
            for sid in stale:
                self.db.forget_label(self.source_user, sid)
            existing_map = self.db.get_label_map(self.source_user)

        # Before any is made: a new label can have the name another one has just given up.
        there = {l["id"]: l for l in tgt_labels}
        self._follow_labels(user_labels, existing_map, there, by_name)
        for l in user_labels:
            if l["id"] in existing_map or self.settings.dry_run:
                continue
            name = l["name"]
            if name in by_name:
                target_id = by_name[name]
            else:
                body = {"name": name, **label_shown(l)}
                if l.get("color"):
                    body["color"] = l["color"]
                try:
                    result = self._retry(lambda b=body: self.tgt.users().labels().create(
                        userId="me", body=b,
                    ).execute())
                except (PermanentAPIError, RuntimeError) as exc:
                    log.warning("[%s] label %s: %s", self.source_user, name, exc)
                    continue
                target_id = result["id"]
                by_name[name] = target_id
                there[target_id] = result
            self.db.record_label(self.source_user, l["id"], target_id, name)
        self._follow_labels([l for l in user_labels if l["id"] not in existing_map],
                            self.db.get_label_map(self.source_user), there, by_name)

    def _follow_labels(self, labels: list[dict], copies: dict, there: dict, by_name: dict) -> None:
        """A label given another name or colour in the old mailbox since it was migrated, or hidden there. Until lesson 235
        its copy kept the first one: the check compares labels by name, so every email that carries it read as different, for good."""
        about = lambda l: [l["name"], l.get("color")]
        for l in labels:
            copy, notes = there.get(copies.get(l["id"])), {f"gmail:label:{l['id']}": about, f"gmail:label_shown:{l['id']}": label_shown}
            due = {key: look for key, look in notes.items()
                   if copy and follows(self.db, self.settings, self.source_user, key, look(l), look(copy))}
            if about in due.values() and by_name.get(l["name"], copy["id"]) != copy["id"]:
                log.info("[%s] label %s is called %s now, a name another label has in the new mailbox: left",
                         self.source_user, copy["name"], l["name"])
                due = {key: look for key, look in due.items() if look is not about}
            if not due:
                continue
            body = {**({"name": l["name"], **({"color": l["color"]} if l.get("color") else {})} if about in due.values() else {}),
                    **(label_shown(l) if label_shown in due.values() else {})}
            try:
                done = self._retry(lambda i=copy["id"], b=body: self.tgt.users().labels().patch(
                    userId="me", id=i, body=b).execute())
            except (PermanentAPIError, RuntimeError) as exc:
                log.warning("[%s] label %s could not be given its new name or look: %s", self.source_user, l["name"], exc)
                continue
            if "name" in body:
                by_name.pop(copy["name"], None)
                by_name[l["name"]] = copy["id"]
                self.db.record_label(self.source_user, l["id"], copy["id"], l["name"])
            for key, look in due.items():
                self.db.setting_carried(self.source_user, key, look(l), look({**copy, **body, **(done or {})}))
            self.stats["labels_followed"] = self.stats.get("labels_followed", 0) + 1

    def _labels_there(self, tid: str) -> list[str] | None:
        """The labels a copy has by now, None for one that somebody deleted. No API sets a coloured star."""
        try:
            labels = self._retry(lambda: self.tgt.users().messages().get(
                userId="me", id=tid, format="minimal").execute(), label="gmail.messages.get").get("labelIds") or []
        except PermanentAPIError as exc:
            if status_of(exc) != 404:
                raise
            return None
        return None if "TRASH" in labels else [l for l in labels if l not in SUPERSTARS]

    def _map_label_ids(self, label_ids: list[str]) -> list[str]:
        label_map = self.db.get_label_map(self.source_user)
        out = []
        for lid in label_ids:
            if lid in SYSTEM_LABELS:
                out.append(lid)
            elif lid in label_map and lid not in getattr(self, "_removed_labels", ()):
                out.append(label_map[lid])
        return out

    # -- insert, made safe to retry -------------------------------------------
    @staticmethod
    def _message_id_header(raw: str) -> str | None:
        """
        The RFC822 Message-ID, pulled out of the base64 payload.

        It has to come from `raw` rather than from `payload.headers`, because
        the fetch uses `format="raw"` and that response carries no parsed
        headers at all -- a lookup against `payload` would silently return
        None for every message and quietly disable the guard below.

        Only a prefix is decoded. Headers sit at the top of the message, and
        this runs on a failure path where decoding a 25 MB attachment to read
        one header would be a poor trade.
        """
        # Up to the end of the header block, not a fixed 8 KB: live (dharan), messages
        # with long Received chains had their Message-ID at byte 8,818 and 11,426, read
        # as missing -- failed in the migration, then refused by the recovery that
        # found the header (mail_identity parses the whole message).
        text = ""
        for size in (8192, 65536, 524288):
            window = raw[: (size // 3) * 4]
            window = window[: len(window) - (len(window) % 4)]   # base64 needs 4s
            if not window:
                return None
            try:
                text = base64.urlsafe_b64decode(window).decode("utf-8", "replace")
            except (ValueError, TypeError):
                return None
            end = min((i for i in (text.find("\r\n\r\n"), text.find("\n\n")) if i >= 0), default=-1)
            if end >= 0:
                text = text[:end]
                break
            if len(window) < (size // 3) * 4:
                break                                # the whole message is decoded
        match = re.search(r"^message-id:\s*(<[^>]+>)", text, re.IGNORECASE | re.MULTILINE)
        return match.group(1) if match else None

    def _find_by_message_id(self, msgid: str,
                            ignore: str | None = None) -> str | None:
        """
        Has this exact message already landed on the target?

        includeSpamTrash is kept, but not for the reason it was added. The
        belief was that an inserted message might be spam-filtered; measured,
        it is not -- insert bypasses the delivery pipeline, which is the whole
        reason this engine uses insert rather than import, and a message asked
        for as INBOX is stored as INBOX (contract_probe: "insert does not
        spam-filter").

        What the flag does buy is Trash. A resumed run can check for a message
        a previous run inserted days earlier, and someone may have deleted it
        since. Without the flag that message is invisible, the guard concludes
        nothing arrived, and the retry restores mail the user threw away.
        """
        # `ignore` is the copy a link repair just trashed. It still carries
        # this exact Message-ID and includeSpamTrash finds it, so without
        # this the adopt path would "resume" onto the broken message the
        # repair was replacing -- reporting success, leaving the ledger
        # pointing into Trash, and never inserting the corrected copy.
        #
        # maxResults rises with it: filtering a single result would turn the
        # trashed copy into "nothing found" even when the corrected copy is
        # sitting there too, and insert a second one. That is the duplicate
        # this whole method exists to prevent.
        query = f"rfc822msgid:{msgid}"
        try:
            self.limiter.acquire()
            resp = self._retry(lambda: self.tgt.users().messages().list(
                userId="me", q=query, maxResults=100 if getattr(self, "recover_unmapped", False) else (2 if self.settings.mail_only_with_links else (1 if ignore is None else 10)),
                includeSpamTrash=True).execute())
        except (PermanentAPIError, RuntimeError):
            if getattr(self, "recover_unmapped", False) or self.settings.mail_only_with_links:
                raise  # recovery must not insert after an inconclusive lookup
            # Cannot tell -- fall through and let the caller insert. A possible
            # duplicate beats refusing to migrate the message at all.
            return None
        found = [m["id"] for m in (resp.get("messages") or [])
                 if m["id"] != ignore]
        if ignore is not None:      # nor the one the repair before this put there: an email can be due more than once (lesson 317)
            found = [i for i in found if self._labels_there(i) is not None]
        if getattr(self, "recover_unmapped", False):
            if found:
                # Gmail returns at most 100 candidates. Probe just those IDs
                # instead of loading the whole mailbox's mappings for each message.
                marks = ",".join("?" for _ in found)
                claimed = {row[0] for row in self.db.conn.execute(
                    f"SELECT target_id FROM id_mapping INDEXED BY ix_map_target "
                    f"WHERE target_id IN ({marks}) AND source_user=? AND type='message'",
                    (*found, self.source_user),
                )}
                found = [tid for tid in found if tid not in claimed]
            if len(found) > 1 or resp.get("nextPageToken"):
                raise RuntimeError(GMAIL_RECOVERY_AMBIGUOUS)
        if self.settings.mail_only_with_links and (len(found) > 1 or resp.get("nextPageToken")):
            # Leftovers a reset moved to Trash are retained, not copies: only more than one LIVE copy is ambiguous
            # (alice, P3.5, 19 Nov 2026: two trashed copies of one Message-ID blocked six messages).
            # Gmail tokens a FULL page even with nothing after it, so a token on a page of two proves nothing: list
            # again with room (ten), and only a full page of ten is "more".
            wide = self._retry(lambda: self.tgt.users().messages().list(
                userId="me", q=query, maxResults=10, includeSpamTrash=True).execute())
            every = [m["id"] for m in (wide.get("messages") or []) if m["id"] != ignore]
            if len(every) < 10:
                live = [t for t in every if "TRASH" not in (self._retry(lambda t=t: self.tgt.users().messages().get(
                    userId="me", id=t, format="minimal").execute()).get("labelIds") or [])]
                if len(live) <= 1:
                    return live[0] if live else every[0]
            raise RuntimeError("Ambiguous destination Message-ID; split delivery blocked")
        return found[0] if found else None

    # A kill between Gmail accepting an insert and the ledger recording it left a copy the next run could
    # not see, and in engine mode it inserted a second (the 10/10 plan's kill-then-rerun test, 15 Nov 2026).
    # An intent row is written just before each insert -- local, no API call -- and only a message with an
    # intent and no mapping is looked up by Message-ID first. Split and recovery runs already always look.
    def _note_insert_intent(self, source_id: str | None) -> None:
        if not source_id:
            return
        with self.db.write() as c:
            c.execute("CREATE TABLE IF NOT EXISTS mail_insert_intent (source_user TEXT NOT NULL, "
                      "source_id TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY(source_user, source_id))")
            c.execute("INSERT OR REPLACE INTO mail_insert_intent VALUES(?,?,datetime('now'))",
                      (self.source_user, source_id))

    def _target_holds_unknown_mail(self) -> bool:
        """The target mailbox holds more than this ledger put there (an earlier import, another ledger, a person's own
        copy): look for each message before inserting it, or every one lands twice (adminless test, p137, 15 Dec 2026:
        384 duplicates). Asked once per user."""
        if not hasattr(self, "_unknown_target_mail"):
            try:
                total = self._retry(lambda: self.tgt.users().getProfile(userId="me").execute(),
                                    label="gmail.getProfile").get("messagesTotal", 0)
                mapped = self.db.conn.execute("SELECT COUNT(*) FROM id_mapping WHERE source_user=? AND type='message'",
                                              (self.source_user,)).fetchone()[0]
                # ponytail: 5 spares Google's welcome mail; a per-message lookup is the cost of being wrong
                self._unknown_target_mail = total - mapped > 5
            except Exception:      # noqa: BLE001 - unknown means look: the slow side, and the safe one (lesson 221)
                self._unknown_target_mail = True
        return self._unknown_target_mail

    def _may_have_landed(self, source_id: str | None) -> bool:
        if not source_id:
            return False
        try:
            hit = self.db.conn.execute("SELECT 1 FROM mail_insert_intent WHERE source_user=? AND source_id=?",
                                       (self.source_user, source_id)).fetchone()
        except Exception:      # no table yet: nothing was ever attempted
            return False
        return bool(hit) and not self.db.get_target_id(self.source_user, source_id, "message")

    def _purge_client(self):
        """The full-mail target client _replace_dms_copy deletes with: one per THREAD, like src/tgt. One cached on the
        instance was shared by the mail workers and glibc aborted the process ("double free or corruption (!prev)",
        rc=-6, a. -> b. 9 Dec 2026, mid-replace)."""
        client = getattr(self._thread_purge, "client", None)
        if client is None:
            from wipe_dms_mail import _client
            client = self._thread_purge.client = _client(self.settings, self.target_user)
        return client

    def _replace_dms_copy(self, source_id, raw: str, body: dict, target: dict, decode):
        """A live copy that IS the source email, links and all: the DMS delivered it before this run could rewrite it.
        Replace it as dms_link_rewrite does (insert the rewritten one into its conversation, read it back, then delete
        the DMS copy). On a. -> b. (7 Dec 2026) the final run refused 9,234 of these and read 280 users FAILED; they
        were fixed by hand over SSH. None when it is not that case (a user edit or another message stays refused)."""
        if not (source_id and self.settings.mail_only_with_links and self.settings.rewrite_drive_links
                and "TRASH" not in (target.get("labelIds") or [])):
            return None
        from dms_link_rewrite import replace_copy, same_mail
        original = self._retry(lambda: self.src.users().messages().get(userId="me", id=source_id, format="raw").execute())
        if not same_mail(decode(original.get("raw", "")), decode(target.get("raw", ""))):
            return None
        new = replace_copy(self, self._purge_client(), source_id, raw, list(body.get("labelIds") or target.get("labelIds") or []),
                           body.get("threadId") or target.get("threadId"), target["id"], 0)
        if new is None:
            raise RuntimeError("DMS copy awaits its link rewrite: the rewritten copy failed its check; both copies kept")
        log.info("[%s] replaced the DMS copy %s with its rewritten email %s", self.source_user, target["id"], new["id"])
        with self._stats_lock:
            self.stats["dms_copies_rewritten"] = self.stats.get("dms_copies_rewritten", 0) + 1
        return {"id": new["id"], "threadId": new.get("threadId") or target.get("threadId")}

    def _insert_once(self, body: dict, media, raw: str,
                     replacing: str | None = None, source_id: str | None = None) -> dict:
        """
        Insert a message, tolerating a transport failure without duplicating it.

        Widening the retry set to transport errors bought reliability at the
        cost of a specific risk, and the risk is not uniform across services.
        A retried `files.create` leaves an orphan in Drive that `verify` sees
        as a surplus; `events.import` is genuinely idempotent through
        iCalUID; but `messages.insert` produces **a second copy of an email a
        user will actually see**, and the retry returns a fresh id which then
        gets written to id_mapping as canonical -- so the ledger records the
        duplicate as the real thing and no later pass can find the first copy.
        "An extra item beats a missing one" is defensible for a Drive orphan.
        It is much weaker for mail.

        So on a transport failure we ask the target whether the message is
        already there, keyed on the RFC822 Message-ID, which is carried
        verbatim by the copy. One extra call on a rare path, and it turns a
        probabilistic duplicate into a deterministic resume.

        The check runs *between* attempts, not around them. That distinction
        is the whole bug this replaced: the dangerous case never raises.

            attempt 1   lands server-side, response lost
            attempt 2   inserts a SECOND copy, returns 200
            decorator   reports success

        A guard wrapped around `_retry` cannot see that. It fires only when
        every attempt failed -- which is exactly the case where nothing was
        inserted and there is nothing to adopt. So the lookup is handed to the
        decorator as `before_retry`, which calls it after each ambiguous
        failure and returns its value instead of re-executing.

        Nothing here changes the first attempt: the common path is unchanged
        and costs nothing extra.
        """
        msgid = self._message_id_header(raw)

        def adopt_if_already_delivered():
            nonlocal replacing
            if not msgid:
                from mail_identity import landed
                existing = landed(self, source_id, raw)
                return {"id": existing, "adopted": True} if existing else None
            existing = self._find_by_message_id(msgid, ignore=replacing)
            if not existing:
                return None
            if getattr(self, "recover_unmapped", False) or self.settings.mail_only_with_links:
                from verify_sample import compare_message
                target = self._retry(lambda: self.tgt.users().messages().get(
                    userId="me", id=existing, format="raw").execute())
                decode = lambda r: base64.urlsafe_b64decode(r + "=" * (-len(r) % 4))
                verdict, _ = compare_message(decode(raw), decode(target.get("raw", "")))
                if verdict == "different":
                    # A target reset left the old, unrewritten copy in Trash.
                    # Preserve it there. Explicit missing-item recovery may
                    # insert the freshly re-read source version even if that
                    # old copy contains links from a previous, wiped mapping.
                    # No existing message is edited or deleted; live conflicts
                    # remain blocked, and retries ignore the retained old copy.
                    if (source_id and "TRASH" in (target.get("labelIds") or [])
                            and self.settings.rewrite_drive_links):
                        original = self._retry(lambda: self.src.users().messages().get(
                            userId="me", id=source_id, format="raw").execute())
                        old_verdict, _ = compare_message(
                            decode(original.get("raw", "")), decode(target.get("raw", "")))
                        expected, count = rewrite_raw(original["raw"], self._drive_link_target)
                        from verify_sample import normalise_message
                        # Who the message is, not how it is encoded: a rewrite may re-encode the body (quoted-printable
                        # to base64, charset quoting), which moves Content-Type and Content-Transfer-Encoding.
                        who = lambda raw: {k: v for k, v in normalise_message(raw)[0].items()   # noqa: E731
                                           if k in ("message-id", "from", "to", "cc", "subject", "date")}
                        same_headers = who(decode(original["raw"])) == who(decode(target["raw"]))
                        # The old copy is the same MESSAGE (same headers) with other link text: the previous run's own
                        # rewritten copy, left in Trash by a reset. Without this every re-run after a reset blocked on its
                        # own leftovers (P3.5, 19 Nov 2026: 1,431 messages). It stays in Trash, untouched.
                        eligible = old_verdict != "different" or same_headers
                        if eligible and count and decode(expected) == decode(raw):
                            replacing = existing
                            self.db.log_audit(self.source_user, source_id, "reset_link_recovery",
                                              "PENDING", "Target copy " + existing + " retained unchanged in Trash; "
                                              "fresh source content with current link mappings will be inserted separately")
                            return None
                    replaced = self._replace_dms_copy(source_id, raw, body, target, decode)
                    if replaced is not None:
                        return replaced
                    raise RuntimeError(GMAIL_RECOVERY_DIFFERENT)
                return {"id": existing, "threadId": target.get("threadId"), "adopted": True}
            log.info("[%s] a previous attempt had already delivered %s; "
                     "adopting it instead of inserting a duplicate",
                     self.source_user, msgid)
            return {"id": existing, "adopted": True}

        insert = lambda: failpoints.hit("gmail.inserted", self.tgt.users().messages().insert(   # noqa: E731
            userId="me", body=body, media_body=media,
            internalDateSource="dateHeader").execute(), user=self.source_user)
        try:
            if not msgid and (self.settings.mail_only_with_links or not source_id):
                raise RuntimeError("Missing-ID delivery requires a source identity and qualified non-split path")
            if (getattr(self, "recover_unmapped", False) or self.settings.mail_only_with_links
                    or self._may_have_landed(source_id) or self._target_holds_unknown_mail()):
                adopted = adopt_if_already_delivered()
                if adopted is not None:
                    return adopted
            self._note_insert_intent(source_id)
            return self._retry(insert, before_retry=adopt_if_already_delivered,
                               label="gmail.messages.insert")
        except TransportExhausted:
            # Every attempt failed, so most likely nothing landed -- but the
            # last failure gets no before_retry call, so check once more
            # rather than reporting a failure for a message that is there.
            adopted = adopt_if_already_delivered()
            if adopted is not None:
                return adopted
            raise

    # -- messages --------------------------------------------------------------
    def _iter_messages(self, query: str):
        token, seen = None, set()
        while True:
            self.limiter.acquire()
            resp = self._retry(lambda t=token: self.src.users().messages().list(
                userId="me", maxResults=500, pageToken=t, q=query,
                includeSpamTrash=True,
            ).execute())
            token = next_page_token(resp, token, seen, "Gmail message inventory")
            for m in resp.get("messages", []):
                if not self.budget.take():
                    return
                yield m
            if not token:
                return

    def _split_unknown_link(self, fid):
        # Positive external ownership evidence is required. A 403/404,
        # source-owned item or unknown Shared Drive cannot be handed off.
        try:
            meta = self._retry(lambda: self.auth.source_drive(self.source_user).files().get(
                fileId=fid, fields="id,owners(emailAddress),driveId", supportsAllDrives=True).execute(),
                label="gmail.split.link_owner")
        except PermanentAPIError as exc:
            # A definite 404 for an id the run never mapped: nobody can rewrite it, so the link
            # reads the same by either route. Blocking on it held back every other message of
            # the mailbox (4 of 758 on audit@s., 695 on info@s.). Counted, never silent.
            if not str(exc).startswith("HTTP 404"):
                raise
            self._scan_count("unreachableLinks", 1)
            return "external"
        owners = [o.get("emailAddress", "").rsplit("@", 1)[-1].lower() for o in meta.get("owners", [])]
        if not owners and meta.get("driveId") and self._foreign_shared_drive(meta["driveId"]):
            # In a shared drive the source tenant does not hold (another organisation's, shared in):
            # nothing here can migrate it, and the link reads the same either way. Live (account 3,
            # 2026-11-03): 3 of it.department@'s links pointed into one and blocked its whole mailbox.
            self._scan_count("foreignSharedDriveLinks", 1)
            return "external"
        return "external" if owners and all(x and x != self.settings.source_domain.lower() for x in owners) else "unresolved"

    def _foreign_shared_drive(self, drive_id: str) -> bool:
        """Is this shared drive outside the source tenant? Asked of the source admin with domain-admin
        access, once per drive: 404 = not the tenant's. Anything unsure is NOT foreign (it blocks)."""
        cache = self.__dict__.setdefault("_drive_owner_cache", {})
        if drive_id not in cache:
            admin = getattr(self.settings, "source_admin", "") or ""
            if not admin:
                return False
            try:
                self._retry(lambda: self.auth.source_drive(admin).drives().get(
                    driveId=drive_id, useDomainAdminAccess=True, fields="id").execute(),
                    label="gmail.split.link_drive")
                cache[drive_id] = False
            except PermanentAPIError as exc:
                cache[drive_id] = str(exc).startswith("HTTP 404")
            except Exception:      # noqa: BLE001 - unsure is not foreign
                return False
        return cache[drive_id]

    def _split_classify(self, mid):
        from split_mail import classify_payload
        self.scan_limiter.acquire()
        try:
            full = self._retry(lambda: self.src.users().messages().get(
                userId="me", id=mid, format="full").execute(), label="gmail.split.text")
        except Exception as exc:
            if status_of(exc) == 404:
                raise RuntimeError(f"Gmail raw read {mid}: {error_detail(exc)}") from exc
            raise
        self._scan_count("bodiesRead", 1)
        self._scan_count("bytesRead", int(full.get("sizeEstimate") or 0))
        if set(full.get("labelIds") or []) & {"DRAFT", "CHAT"}:
            return full, None
        def text_attachment(aid):
            self.scan_limiter.acquire()
            self._scan_count("attachmentReads", 1)
            return self._retry(lambda: self.src.users().messages().attachments().get(
                userId="me", messageId=mid, id=aid).execute(), label="gmail.split.text_attachment")
        def raw():
            self.scan_limiter.acquire()
            self._scan_count("rawReads", 1)
            try:
                got = self._retry(lambda: self.src.users().messages().get(
                    userId="me", id=mid, format="raw").execute(), label="gmail.split.raw")
            except Exception as exc:
                if status_of(exc) == 404:
                    raise RuntimeError(f"Gmail raw read {mid}: {error_detail(exc)}") from exc
                raise
            data = got.get("raw", "")
            return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
        return full, classify_payload(full, self._drive_link_target, text_attachment, self._split_unknown_link, raw)

    def _migrate_one_message(self, ref: dict) -> None:
        """One message, start to finish. Extracted so a pool can run
        several at once -- every branch that used to `continue` the
        loop now simply returns."""
        mid = ref["id"]
        prior = self.db.get_audit(self.source_user, mid, "message")
        if (prior and prior["status"] == "FAILED_SPLIT" and not self.settings.mail_only_with_links
                and not getattr(self, "recover_unmapped", False)):
            self._bump("failed")
            return
        already = self.db.get_target_id(self.source_user, mid, "message")
        # The cheap skip, and the reason this lookup comes before any API
        # call. Redo mode has to give it up: whether a migrated message needs
        # repairing can only be answered by reading it.
        # Both, not either: with rewriting off a redo would trash the target
        # copy and insert a byte-identical one, which is destruction with no
        # repair attached.
        redo = (self.settings.redo_unrewritten_links
                and self.settings.rewrite_drive_links)
        if already and not redo:
            self._bump("skipped")
            return
        if self.settings.mail_only_with_links and not already:
            try:
                cached = self._cached_split_result(mid)
                classified, plan = cached if cached is not None else self._split_classify(mid)
                if plan and plan["route"] == "BLOCKED":
                    raise RuntimeError("Unresolved Drive link mapping: " + ", ".join(plan["unresolved"]))
                if plan and plan.get("encrypted"):
                    # Recorded, never silent: nothing in it could be read, so it goes as it is.
                    encrypted_why = plan["why"]
                    self.db.log_audit(self.source_user, mid, "message_link", "LINK_SCAN_ENCRYPTED", encrypted_why)
                if plan and plan["route"] == "DMS":
                    prior = self.db.get_audit(self.source_user, mid, "message")
                    detail = plan.get("why") or "no changed Drive link; awaiting verified DMS delivery"
                    if not (prior and prior["status"] == DELIVERED_BY_DMS):
                        self.db.log_audit(self.source_user, mid, "message", DEFERRED_TO_DMS, detail)
                    self._bump("skipped")
                    return
                if plan and not self.settings.rewrite_drive_links:
                    raise RuntimeError("Split mail with changed links requires rewriting enabled")
                if plan is None:
                    label_ids = classified.get("labelIds") or []
                    self.db.log_audit(self.source_user, mid, "message",
                                      "SKIPPED_IS_DRAFT" if "DRAFT" in label_ids else "SKIPPED_CHAT")
                    self._bump("skipped")
                    return
            except Exception as exc:
                if self._source_message_gone(exc):
                    self._record_source_gone(mid, exc)
                else:
                    self.db.log_audit(self.source_user, mid, "message", "FAILED_SPLIT" if self.settings.mail_only_with_links else "FAILED",
                                      "Split classification incomplete: " + str(exc)[:300])
                    self._bump("failed")
                return
        try:
            from verification_reads import gmail_raw
            _, full = gmail_raw(self.src, mid, lambda fn: self._retry(fn, label="gmail.messages.get"))
        except (PermanentAPIError, RuntimeError) as exc:
            if already:      # only its links were to be corrected: the copy stands, and so does its record
                if self._source_message_gone(exc):
                    self.db.log_audit(self.source_user, mid, "link_pending", "LINK_RESOLVED", "deleted in the old mailbox since")
                self._bump("failed")
                return
            if self._source_message_gone(exc):
                self._record_source_gone(mid, exc)
            else:
                self.db.log_audit(self.source_user, mid, "message", "FAILED_SPLIT" if self.settings.mail_only_with_links else "FAILED", str(exc))
                self._bump("failed")
            return
        label_ids = full.get("labelIds") or []
        if "CHAT" in label_ids:
            self.db.log_audit(self.source_user, mid, "message", "SKIPPED_CHAT")
            self._bump("skipped")
            return
        if "DRAFT" in label_ids:
            # messages.list returns draft messages too. Inserting one here
            # creates a draft, and _migrate_drafts() would then create a
            # second copy of the same thing -- every draft duplicated.
            # The dedicated draft pass owns these.
            self.db.log_audit(self.source_user, mid, "message",
                              "SKIPPED_IS_DRAFT",
                              "handled by the drafts pass, not as a message")
            self._bump("skipped")
            return
        raw = full.get("raw", "")
        if not isinstance(raw, str):
            raw = raw.decode()
        if already:   # implies redo; see above
            # Repairing mail migrated before rewriting was on. Only touch what
            # a rewrite would actually change -- everything else is left
            # exactly as it is, so a redo pass over a healthy mailbox moves
            # nothing.
            # Has this one already been repaired? The question below is
            # asked of the SOURCE message, which still names source files
            # and always will -- so on its own it answers "yes, repair
            # this" on every pass, forever. Each pass then trashed the
            # current copy and inserted another. Measured live: the same 38
            # messages repaired on every run.
            #
            # The ledger already records each repair, and audit_log upserts
            # on (source_user, item_id, item_type), so the row is exactly
            # one per message and is written only after the insert
            # succeeded.
            #
            # ponytail: a partially-repaired message (links whose Drive
            # files had not migrated yet) is not retried once its row
            # exists. Re-check the TARGET copy for source ids if that
            # becomes real; it costs one extra fetch per message.
            if self.db.already_repaired(self.source_user, mid) and not getattr(self, "due_again", False):
                self._bump("skipped")
                return
            _, would = rewrite_raw(raw, self._drive_link_target)
            if not would:
                self._bump("skipped")
                return
            try:
                # Whoever reads it there has the last word: what they deleted stays deleted, and the corrected copy
                # keeps what they made of the first one (read, starred, put away, labelled) (lesson 317).
                there = self._labels_there(already)
                if there is None:
                    self.db.log_audit(self.source_user, mid, "link_pending", "LINK_RESOLVED", "deleted in the new mailbox")
                    self._bump("skipped")
                    return
                # Trash, not delete: recoverable for 30 days if this turns out
                # to be the wrong call. The corrected copy is inserted below.
                self._retry(lambda t=already: self.tgt.users().messages().trash(
                    userId="me", id=t).execute(), label="gmail.messages.trash")
            except (PermanentAPIError, RuntimeError) as exc:
                # Leave the mapping alone. Forgetting it after a failed trash
                # would insert a second copy and leave the broken one in the
                # inbox beside it.
                self.db.log_audit(self.source_user, mid, "message",
                                  "FAILED", f"redo: could not trash target: {exc}")
                self._bump("failed")
                return
            self.db.forget_mapping(self.source_user, mid, "message")
            # Its own item_type, like link_rewrite. audit_log upserts on
            # (source_user, item_id, item_type), so filing this under
            # "message" let the message's own SUCCESS row overwrite it
            # moments later -- the repair erased its own record, and the
            # check that looks for repairs reported none while 38 had run.
            before = self.db.get_audit(self.source_user, mid, "link_repair")      # those an earlier repair put there stay known
            self.db.log_audit(self.source_user, mid, "link_repair", "SUCCESS", "; ".join(filter(None, (
                f"{would} link(s) needed repointing; old copy trashed {already}", before and before["error_message"]))))
        # `raw` is already base64url, and `body["raw"]` wants base64url --
        # decoding it only to re-encode the identical bytes doubled peak
        # memory per message and burned CPU on every one. The decode is now
        # deferred to the large-message branch, which is the only place the
        # actual bytes are needed. Size is derived from the encoded length
        # instead: base64 is 4 chars per 3 bytes, and `raw` is unpadded
        # urlsafe, so this is exact to within two bytes -- far tighter than
        # a threshold whose job is only to choose an upload strategy.
        # Classification used decoded text parts. Re-evaluate the exact raw
        # delivery body before inserting, in case the message changed meanwhile.
        if self.settings.mail_only_with_links:
            _, changed_now = rewrite_raw(raw, self._drive_link_target)
            if not changed_now:
                self.db.log_audit(self.source_user, mid, "message", "FAILED_SPLIT" if self.settings.mail_only_with_links else "FAILED",
                                  "Split classification changed before delivery; re-inventory required")
                self._bump("failed")
                return

        if self.settings.rewrite_drive_links:
            # Before approx_bytes, which sizes the upload strategy off the
            # encoded length -- a rewrite can change it.
            left: set = set()
            linked: set = set()

            def look(fid):
                hit = self._drive_link_target(fid)
                if hit is None:
                    left.add(fid)
                else:
                    linked.add(fid)
                return hit
            raw, rewritten = rewrite_raw(raw, look)
            # A link whose file has no copy yet keeps its source id (safe, never corrupted). Recorded, so
            # repair.relink_pending_mail repoints it once the file is copied: F-disk, a. -> b., 13 Dec 2026 --
            # 29 emails written while a full disk held their files back; the repair copied the files ten
            # minutes later and nothing went back to the mail.
            if left:
                self.db.log_audit(self.source_user, mid, "link_pending", "LINK_PENDING", json.dumps(sorted(left)))
            elif (row := self.db.get_audit(self.source_user, mid, "link_pending")) and row["status"] == "LINK_PENDING":
                self.db.log_audit(self.source_user, mid, "link_pending", "LINK_RESOLVED", "")
            if linked:
                self.db.record_mail_links(self.source_user, mid, linked)
            if rewritten:
                self._bump("links_rewritten", rewritten)
                # Recorded, not only counted. links_rewritten was an
                # in-memory counter that reached no report and no UI, so a
                # feature whose entire job is invisible by design -- the mail
                # looks identical either way -- produced no evidence it had
                # run. Confirming 17 rewritten links on the live tenant meant
                # querying the target Gmail API by hand; an operator had
                # nothing to look at, and a silent no-op is indistinguishable
                # from a silent success.
                #
                # One row per message, keyed like every other item, so it
                # lands in the volume table with no UI work: the count is
                # messages repaired, and the detail carries how many links
                # inside that message moved.
                self.db.log_audit(self.source_user, mid, "link_rewrite",
                                  "SUCCESS",
                                  f"{rewritten} Drive link(s) repointed at "
                                  f"the target copy")
        approx_bytes = (len(raw) * 3) // 4
        mapped_labels = there if already else self._map_label_ids(label_ids)

        if self.settings.dry_run:
            log.info("[DRY RUN] would insert message %s", mid)
            self._bump("inserted")
            return
        # One conversation at a time: messages run on a pool, and two replies
        # read together would each find no target thread and start their own.
        # Different conversations still run side by side.
        src_thread = full.get("threadId")
        from mail_identity import alike
        with self._conversation_lock(src_thread), contextlib.nullcontext() if self._message_id_header(raw) else alike(self, raw):
            self._deliver(mid, raw, mapped_labels, approx_bytes, already, src_thread)

    @staticmethod
    def _source_message_gone(exc) -> bool:
        """A listed source message that disappears before its raw read is a recorded skip, not a failure."""

        return status_of(exc) == 404 and "gmail raw read" in str(exc).lower()

    def _record_source_gone(self, mid, exc) -> None:
        self.db.log_audit(self.source_user, mid, "message", "SOURCE_GONE",
                          "Source message returned HTTP 404 after listing; recorded as gone. " + str(exc)[:300])
        self._bump("skipped")

    def _conversation_lock(self, src_thread: str | None):
        if not src_thread:
            return contextlib.nullcontext()
        return self._conv_locks[hash(src_thread) % len(self._conv_locks)]

    def _deliver(self, mid: str, raw: str, mapped_labels: list, approx_bytes: int,
                 already, src_thread: str | None) -> None:
        body: dict = {"labelIds": mapped_labels}
        # Into the conversation its thread's first copy started, by id. Gmail's
        # own grouping from headers was close but not exact; this is exact.
        tgt_thread = (self.db.get_target_id(self.source_user, src_thread, "thread")
                      if src_thread else None)
        if tgt_thread:
            body["threadId"] = tgt_thread
        media = None
        path = None
        if approx_bytes > LARGE_MESSAGE_THRESHOLD:
            path = os.path.join(self.settings.scratch_dir, uuid.uuid4().hex)
            os.makedirs(self.settings.scratch_dir, exist_ok=True)
            with open(path, "wb") as fh:
                fh.write(base64.urlsafe_b64decode(raw))
            media = MediaFileUpload(path, mimetype="message/rfc822", resumable=True)
        else:
            media = _small_upload(raw)
            if media is None:
                body["raw"] = raw

        try:
            # `already` is set only on a link repair, and by here its copy has
            # been trashed. It keeps this exact Message-ID, so the adopt path
            # must not resume onto it.
            try:
                result = self._insert_once(body, media, raw, replacing=already, source_id=mid)
            except PermanentAPIError as exc:
                if "threadId" not in body:
                    raise
                # The target thread is gone (trashed, purged). The message is
                # worth more than its grouping: insert it on its own.
                body.pop("threadId")
                if str(exc).startswith("HTTP 404"):
                    # And the rest of its conversation follows it: with the dead thread still recorded, every later
                    # message was refused by it too and landed alone (lesson 209).
                    tgt_thread = None
                if path:
                    media = MediaFileUpload(path, mimetype="message/rfc822", resumable=True)
                elif "raw" not in body:
                    media = _small_upload(raw)
                result = self._insert_once(body, media, raw, replacing=already, source_id=mid)
        except (PermanentAPIError, RuntimeError) as exc:
            self.db.log_audit(self.source_user, mid, "message", "FAILED_SPLIT" if self.settings.mail_only_with_links else "FAILED", str(exc))
            self._bump("failed")
            return
        finally:
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass

        self.db.record_mapping(self.source_user, mid, result["id"], "message")
        if src_thread and not tgt_thread and result.get("threadId"):
            self.db.record_mapping(self.source_user, src_thread, result["threadId"], "thread")
        self.db.log_audit(self.source_user, mid, "message", "SUCCESS",
                          bytes_moved=approx_bytes)
        self._bump("inserted")
        from mail_completion import full_mail_check
        if ((getattr(self.settings, "migration_checks_enabled", False) and full_mail_check(self.settings)) or self.settings.mail_only_with_links
                or getattr(self, "recover_unmapped", False)):
            from migration_checks import verify_written_mail
            verified = verify_written_mail(self, mid, result["id"], raw, mapped_labels,
                                            allow_label_fix=(not result.get("adopted", False)
                                                             or getattr(self, "recover_unmapped", False)))
            if not verified:
                with self._stats_lock:
                    self.stats["inline_verification_failed"] = self.stats.get("inline_verification_failed", 0) + 1
            prior_reset = self.db.get_audit(self.source_user, mid, "reset_link_recovery")
            if prior_reset and prior_reset["status"] == "PENDING":
                self.db.log_audit(self.source_user, mid, "reset_link_recovery",
                                  "SUCCESS" if verified else "NEEDS_ATTENTION",
                                  "Old target copy retained in Trash; fresh copy " + result["id"] +
                                  (" content and labels verified" if verified else " requires verification"))

    def _scan_count(self, key, n):
        with self._scan_lock:
            self._link_scan[key] = self._link_scan.get(key, 0) + n

    def _list_ids(self, q):
        return set(self._iter_search_ids(q))

    def _iter_search_ids(self, q):
        token, seen = None, set()
        while True:
            self.limiter.acquire()
            resp = self._retry(lambda t=token: self.src.users().messages().list(
                userId="me", maxResults=500, pageToken=t, q=q, includeSpamTrash=True,
            ).execute(), label="gmail.split.search")
            self._scan_count("listCalls", 1)
            token = next_page_token(resp, token, seen, "Gmail search inventory")
            for message in resp.get("messages", []):
                yield message["id"]
            if not token:
                return

    def _scan_failed(self, mid: str, exc: Exception) -> None:
        """A pre-delivery scan that could not read one message. An unmapped message is held (FAILED_SPLIT) so the
        DMS never carries its links unrewritten. A message already MAPPED is done -- moved, or the DMS copy adopted
        and rewritten -- and keeps its status: the failure is its own row. On a. -> b. a scan that timed out on
        8 Dec 2026 wrote FAILED_SPLIT over 203 emails rewritten (link_rewrite SUCCESS) and verified the day before,
        and every count then read them as owed."""
        note = "Pre-delivery link scan: " + str(exc)[:300]
        if self.db.get_target_id(self.source_user, mid, "message"):
            self.db.log_audit(self.source_user, mid, "message_link", "LINK_SCAN_FAILED", note)
        else:
            self.db.log_audit(self.source_user, mid, "message", "FAILED_SPLIT", note)

    def _known_link_ids(self):
        """Messages an earlier full read proved carry a Drive link: rewritten, or blocked
        on one. Independent of Gmail's search, so they measure its recall."""
        rows = self.db.conn.execute(
            "SELECT item_id FROM audit_log WHERE source_user=? AND ("
            "(item_type='link_rewrite' AND status='SUCCESS') OR (item_type='message' "
            "AND status='FAILED_SPLIT' AND (error_message LIKE '%Unresolved Drive link%' "
            "OR error_message LIKE 'Pre-delivery link scan:%')))",
            (self.source_user,)).fetchall()
        # 'link_rewrite' rows are also written for a native Doc/Sheet whose inner links the Drive pass repointed, and their
        # item_id is a Drive file id: dms_link_rewrite then tried to read it as a message (Gmail 400 invalidArgument, c01,
        # 2 Dec 2026). A Gmail id is 16 hex digits; a Drive id is 25-44 base64 characters.
        return {r[0] for r in rows if re.fullmatch(r"[0-9a-f]{12,20}", r[0] or "")}

    def _save_link_scan(self):
        with self._scan_lock:
            report = dict(self._link_scan)
        rss = __import__("resource").getrusage(__import__("resource").RUSAGE_SELF).ru_maxrss
        report["maxRssMb"] = round(rss / (1 << 20 if sys.platform == "darwin" else 1 << 10), 1)
        with self.db.write() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS mail_link_scans (source_user TEXT NOT NULL, "
                         "started_at TEXT NOT NULL, report TEXT NOT NULL, "
                         "PRIMARY KEY (source_user, started_at))")
            conn.execute("INSERT OR REPLACE INTO mail_link_scans VALUES (?,?,?)",
                         (self.source_user, report["startedAt"], json.dumps(report)))

    def _begin_split_scan(self):
        """Create a disk-backed cache for pre-delivery classifications.

        A large mailbox cannot keep every message id and classification in RAM
        while it waits for the whole-mailbox safety scan to finish.
        """
        scan_id = uuid.uuid4().hex
        self._split_scan_id = scan_id
        with self.db.write() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS gmail_split_scan ("
                         "source_user TEXT NOT NULL, scan_id TEXT NOT NULL, message_id TEXT NOT NULL, "
                         "classified TEXT NOT NULL, plan TEXT, "
                         "PRIMARY KEY(source_user, scan_id, message_id))")
            conn.execute("CREATE TABLE IF NOT EXISTS gmail_split_candidates ("
                         "source_user TEXT NOT NULL, scan_id TEXT NOT NULL, category TEXT NOT NULL, "
                         "message_id TEXT NOT NULL, "
                         "PRIMARY KEY(source_user, scan_id, category, message_id))")
            # A process stop can leave an abandoned preflight. The next run for
            # this mailbox supersedes it and drops its scratch rows.
            conn.execute("DELETE FROM gmail_split_scan WHERE source_user=?", (self.source_user,))
            conn.execute("DELETE FROM gmail_split_candidates WHERE source_user=?", (self.source_user,))
        return scan_id

    def _flush_split_candidates(self, scan_id, category, ids):
        if not ids:
            return
        with self.db.write() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO gmail_split_candidates VALUES (?,?,?,?)",
                [(self.source_user, scan_id, category, mid) for mid in ids],
            )

    def _store_search_ids(self, query, category, scan_id):
        batch = []
        for mid in self._iter_search_ids(query):
            batch.append(mid)
            if len(batch) >= 500:
                self._flush_split_candidates(scan_id, category, batch)
                batch.clear()
        self._flush_split_candidates(scan_id, category, batch)
        return int(self.db.conn.execute(
            "SELECT COUNT(*) FROM gmail_split_candidates "
            "WHERE source_user=? AND scan_id=? AND category=?",
            (self.source_user, scan_id, category),
        ).fetchone()[0])

    def _store_missed_known_links(self, scan_id):
        """Add prior proven link IDs missed by Gmail search, using SQL set operations."""
        known_where = "(item_type='link_rewrite' AND status='SUCCESS') OR " \
                      "(item_type='message' AND status='FAILED_SPLIT' " \
                      "AND (error_message LIKE '%Unresolved Drive link%' " \
                      "OR error_message LIKE 'Pre-delivery link scan:%'))"
        with self.db.write() as conn:
            total = int(conn.execute(
                f"SELECT COUNT(DISTINCT item_id) FROM audit_log WHERE source_user=? AND ({known_where})",
                (self.source_user,),
            ).fetchone()[0])
            conn.execute(
                "INSERT OR IGNORE INTO gmail_split_candidates "
                "SELECT ?,?, 'known', a.item_id FROM audit_log a "
                "WHERE a.source_user=? AND (" + known_where + ") AND NOT EXISTS ("
                "SELECT 1 FROM gmail_split_candidates c WHERE c.source_user=? AND c.scan_id=? "
                "AND c.category LIKE 'term:%' AND c.message_id=a.item_id)",
                (self.source_user, scan_id, self.source_user, self.source_user, scan_id),
            )
            missed = int(conn.execute(
                "SELECT COUNT(*) FROM gmail_split_candidates "
                "WHERE source_user=? AND scan_id=? AND category='known'",
                (self.source_user, scan_id),
            ).fetchone()[0])
        return total, missed

    def _search_has(self, scan_id, category, message_id):
        if category == "candidate":
            where = "category LIKE 'term:%' OR category='known'"
        else:
            where = "category=?"
        row = self.db.conn.execute(
            "SELECT 1 FROM gmail_split_candidates WHERE source_user=? AND scan_id=? AND (" + where + ")" +
            " AND message_id=? LIMIT 1",
            ((self.source_user, scan_id, message_id) if category == "candidate" else
             (self.source_user, scan_id, category, message_id)),
        ).fetchone()
        return row is not None

    def _count_search_candidates(self, scan_id):
        return int(self.db.conn.execute(
            "SELECT COUNT(DISTINCT message_id) FROM gmail_split_candidates "
            "WHERE source_user=? AND scan_id=? AND (category LIKE 'term:%' OR category='known')",
            (self.source_user, scan_id),
        ).fetchone()[0])

    def _flush_split_scan(self, scan_id, rows):
        if not rows:
            return
        with self.db.write() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO gmail_split_scan "
                "(source_user, scan_id, message_id, classified, plan) VALUES (?,?,?,?,?)",
                [(self.source_user, scan_id, mid, json.dumps(classified),
                  json.dumps(plan) if plan is not None else None)
                 for mid, classified, plan in rows],
            )

    def _cached_split_result(self, mid):
        scan_id = getattr(self, "_split_scan_id", None)
        if not scan_id:
            return None
        row = self.db.conn.execute(
            "SELECT classified, plan FROM gmail_split_scan "
            "WHERE source_user=? AND scan_id=? AND message_id=?",
            (self.source_user, scan_id, mid),
        ).fetchone()
        if row is None:
            return None
        return json.loads(row[0]), json.loads(row[1]) if row[1] is not None else None

    def _clear_split_scan(self):
        scan_id = getattr(self, "_split_scan_id", None)
        if scan_id:
            with self.db.write() as conn:
                conn.execute("DELETE FROM gmail_split_scan WHERE source_user=? AND scan_id=?",
                             (self.source_user, scan_id))
                conn.execute("DELETE FROM gmail_split_candidates WHERE source_user=? AND scan_id=?",
                             (self.source_user, scan_id))
            self._split_scan_id = None

    def _scan_split_before_delivery(self, query):
        """Classify source mail before the first content insert.

        Exhaustive mode reads every message. Search mode reads only the candidates
        Gmail's own search names (LINK_SEARCHES, plus every message this ledger already
        proved link-bearing); the rest are routed to the DMS unread and say so.
        Keep only route/label metadata, never raw mail/attachments. A blocked
        reference or unread candidate prevents DMS handoff and any content copy.
        Existing target mappings must not exempt source mail from this scan.
        """
        from db import utc_now
        mode = (getattr(self.settings, "mail_link_scan", "exhaustive") or "exhaustive").lower()
        if mode not in ("search", "exhaustive"):
            raise ValueError("MAIL_LINK_SCAN must be search or exhaustive")
        scan_id = self._begin_split_scan()
        staged = []
        message_count = 0
        self._link_scan = {"mode": mode, "query": query, "startedAt": utc_now(), "state": "SEARCHING",
                           "examined": 0, "blocked": 0, "notRead": 0, "bodiesRead": 0, "bytesRead": 0,
                           "attachmentReads": 0, "listCalls": 0}
        began = time.monotonic()
        search_mode = mode == "search"
        search_counts = None
        if mode == "search":
            searches = {}
            for term in LINK_SEARCHES:
                category = "term:" + term
                searches[term] = self._store_search_ids(
                    f"{term} {query}".strip(), category, scan_id)
            known_count = missed = None
            if not query:
                known_count, missed = self._store_missed_known_links(scan_id)
            self._store_search_ids(f"in:drafts {query}".strip(), "draft", scan_id)
            self._store_search_ids(f"in:chats {query}".strip(), "chat", scan_id)
            search_counts = {"candidates": self._count_search_candidates(scan_id),
                             "knownLinkMessages": known_count, "recallMissed": missed}
            self._link_scan.update(searches=searches, **search_counts,
                                   searchSeconds=round(time.monotonic() - began, 1))
            log.info("[%s] mail link search: %d candidates (%s); %s known link messages missed by search",
                     self.source_user, search_counts["candidates"], json.dumps(searches),
                     "n/a" if query else missed)
        # Read each mailbox once (the 10/10 plan): the link inventory beside the Drive pass already read this
        # mailbox with this same classifier. A whole-mailbox exhaustive scan skips what it proved free of Drive
        # links -- Gmail never changes a message's content -- and reads the rest: links, the unjudged, and
        # anything that arrived after it. A delta window or no complete inventory reads everything as before.
        known_inventory = False
        if mode == "exhaustive" and not query:
            import mail_dead_links
            known_inventory = mail_dead_links.inventory_complete(self.db, self.source_user)
            if known_inventory:
                self._link_scan.update(inventoryProven=mail_dead_links.proven_count(
                    self.db, self.source_user, mail_dead_links.FREE))
        self._link_scan["state"] = "READING"
        self._save_link_scan()
        workers = max(int(getattr(self.settings, "mail_workers", 1) or 1),
                      int(getattr(self.settings, "mail_scan_workers", 1) or 1))
        self._link_scan.update(scanWorkers=workers, scanQps=getattr(self.scan_limiter, "rate", None))

        def inspect(ref):
            # Returning only classification metadata bounds retained memory even
            # when a text part is large. No binary attachment is requested.
            classified, plan = self._split_classify(ref["id"])
            if plan and plan["route"] == "BLOCKED":
                raise RuntimeError("Unresolved Drive link mapping: " + ", ".join(plan["unresolved"]))
            return {"labelIds": classified.get("labelIds", [])}, plan

        def stage(mid, result):
            staged.append((mid, result[0], result[1]))
            if len(staged) >= 500:
                self._flush_split_scan(scan_id, staged)
                staged.clear()

        def collect(completed):
            for future in completed:
                mid = pending.pop(future)
                try:
                    stage(mid, future.result())
                except Exception as exc:
                    self._scan_failed(mid, exc)
                    self._scan_count("blocked", 1)
                self._scan_count("examined", 1)
                if self._link_scan["examined"] % 500 == 0:
                    self._save_link_scan()
                if self._link_scan["examined"] % 100 == 0:
                    log.info("[%s] mail pre-delivery scan: %d examined, %d blocked",
                             self.source_user, self._link_scan["examined"], self._link_scan["blocked"])

        pending = {}
        try:
            with futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="mail-scan") as pool:
                for ref in self._iter_messages(query):
                    if shutdown_requested():
                        raise RuntimeError("Mail link scan interrupted; DMS handoff not ready")
                    message_count += 1
                    mid = ref["id"]
                    known_kind = (mail_dead_links.proven_kind(self.db, self.source_user, mid)
                                  if known_inventory else None)
                    if known_kind is not None and known_kind != 1:
                        import mail_dead_links
                        labels = (["DRAFT"] if known_kind == mail_dead_links.DRAFT else
                                  ["CHAT"] if known_kind == mail_dead_links.CHAT else None)
                        stage(mid, (({"labelIds": labels}, None) if labels else
                                    ({"labelIds": []}, {"route": "DMS", "changed": {}, "unresolved": [],
                                     "linkIds": [], "why": "proved free of Drive links by the link inventory"})))
                        self._scan_count("notRead", 1)
                        continue
                    if search_mode and not self._search_has(scan_id, "candidate", mid):
                        labels = (["DRAFT"] if self._search_has(scan_id, "draft", mid) else
                                  ["CHAT"] if self._search_has(scan_id, "chat", mid) else None)
                        stage(mid, (({"labelIds": labels}, None) if labels else
                                    ({"labelIds": []}, {"route": "DMS", "changed": {},
                                     "unresolved": [], "linkIds": [], "why": NOT_A_CANDIDATE})))
                        self._scan_count("notRead", 1)
                        continue
                    pending[pool.submit(inspect, ref)] = mid
                    if len(pending) >= workers * 2:
                        completed, _ = futures.wait(pending, return_when=futures.FIRST_COMPLETED)
                        collect(completed)
                while pending:
                    if shutdown_requested():
                        raise RuntimeError("Mail link scan interrupted; DMS handoff not ready")
                    completed, _ = futures.wait(pending, return_when=futures.FIRST_COMPLETED)
                    collect(completed)
            self._flush_split_scan(scan_id, staged)
            staged.clear()
        except RuntimeError:
            self._link_scan["state"] = "INTERRUPTED"
            self._save_link_scan()
            self._clear_split_scan()
            raise
        except BaseException:
            self._clear_split_scan()
            raise
        blocked = self._link_scan["blocked"]
        self._link_scan.update(state="BLOCKED" if blocked else "DONE", messages=message_count,
                               scanSeconds=round(time.monotonic() - began, 1), finishedAt=utc_now())
        self._save_link_scan()
        log.info("[%s] mail pre-delivery scan complete (%s): %d messages, %d bodies read, %d not read, %d blocked",
                 self.source_user, mode, message_count, self._link_scan["bodiesRead"],
                 self._link_scan["notRead"], blocked)
        if blocked:
            self._owe_clean_mail_to_dms()
            self._clear_split_scan()
            raise RuntimeError(f"Mail link scan blocked on {blocked} messages; DMS not ready")
        # Re-list only after the entire mailbox passed the safety scan. The
        # classifications are held in SQLite, so this remains bounded in RAM.
        return self._iter_messages(query)

    def _owe_clean_mail_to_dms(self):
        """A blocked scan never reaches delivery, so the mail it proved needs no rewrite would
        carry no ledger row and read as lost: the repair's missing-mail recovery then copied a whole
        mailbox through the engine (734 messages, live, 2026-10-30), ahead of the DMS. Record it as
        owed to the DMS, as delivery would have."""
        scan_id = getattr(self, "_split_scan_id", None)
        if not scan_id:
            return
        rows = self.db.conn.execute(
            "SELECT message_id, plan FROM gmail_split_scan "
            "WHERE source_user=? AND scan_id=? AND plan IS NOT NULL",
            (self.source_user, scan_id),
        ).fetchall()     # read it all first: a write while this cursor is open upgrades a stale WAL snapshot,
        # which fails at once as "database is locked" once another shard has committed (a. -> b., 7 Dec 2026: 35 errors)
        for mid, plan_json in rows:
            plan = json.loads(plan_json)
            if not plan or plan.get("route") != "DMS" or self.db.get_target_id(self.source_user, mid, "message"):
                continue
            prior = self.db.get_audit(self.source_user, mid, "message")
            if not prior or prior["status"] not in (DELIVERED_BY_DMS, "SUCCESS"):
                detail = plan.get("why") or "no changed Drive link; awaiting verified DMS delivery"
                self.db.log_audit(self.source_user, mid, "message", DEFERRED_TO_DMS, detail)

    def run(self, delta: bool = False, since_epoch_days: int = 0,
            drive_in_scope: bool = True) -> dict:
        # Link rewriting resolves source file ids through id_mapping, so Drive goes first. An email that comes before its
        # file notes the link (link_pending) and is put right once the file has a copy (repair.relink_pending_mail), also
        # when nobody's file has one yet: the first person to sign in may have none of their own (lesson 320).
        #
        # Not in split mode: an email whose link cannot be resolved is held there, and with no file migrated that is every
        # one. Checked here, before a single message is inserted. A flag that silently does nothing is worse than one that
        # is off -- off is at least honest about it.
        if (self.settings.rewrite_drive_links and self.settings.mail_only_with_links
                and not self.db.has_drive_mappings()):
            # Only a problem when Drive is coming. Drive runs before Gmail in
            # the same dispatch, so if it was in scope its mappings exist by
            # now and this never fires. If it is NOT in this migration at all
            # there is nothing to repoint links to and never will be, so
            # refusing to start would block every mail-only migration over a
            # rewrite that could not have happened either way.
            if not drive_in_scope:
                log.warning(
                    "[%s] Drive links will not be rewritten: no Drive has "
                    "migrated and Drive is not part of this run, so there is "
                    "no target file to point them at. They will keep naming "
                    "the source tenant.", self.source_user)
                self.settings.rewrite_drive_links = False
            else:
                raise RuntimeError(
                    "REWRITE_DRIVE_LINKS is on but no Drive files have "
                    "migrated yet, so every link in this mail would stay "
                    "pointed at the source tenant -- permanently, because "
                    "re-running skips messages already inserted. Migrate "
                    "Drive first (or unset REWRITE_DRIVE_LINKS to accept "
                    "dead links)."
                )
        # A mailbox is the largest item count in the system, and every message
        # costs a get_target_id before anything else happens.
        self.db.preload_mappings(self.source_user)
        self.sync_labels()
        history_start = self._source_history_id()
        # A repair is a full-history operation. The mail that needs it is
        # precisely the OLD mail -- copied before rewriting was switched on --
        # so a delta window would scan the days where nothing is broken and
        # report a clean run having repaired nothing. And the repair pass can
        # only reach an already-migrated user through delta, because migrate
        # filters out anyone already done.
        redo = (self.settings.redo_unrewritten_links
                and self.settings.rewrite_drive_links)
        if redo and delta and since_epoch_days:
            log.info("[%s] repairing links: ignoring the %d-day delta window, "
                     "because the mail that needs repair is the old mail",
                     self.source_user, since_epoch_days)
        query = ("" if redo else
                 f"newer_than:{since_epoch_days}d"
                 if delta and since_epoch_days else "")
        import scope_filter      # the account's date window, if one was chosen (the same one tally and verify apply)
        query = scope_filter.gmail_query(query, scope_filter.load(getattr(self.db, "conn", None)))

        # Messages are the largest item count in the system and each one is
        # two round trips (get + insert) that spend nearly all their time
        # waiting. Serially that left the account's budget mostly idle -- the
        # same gap measured on the seeder, where fixing it cut per-user wall
        # time by 2.3x. Pagination stays serial: it is inherently sequential
        # and cheap next to the per-message work.
        # migrate_user() only checks SHUTDOWN between whole services, so a
        # mailbox with many messages would otherwise run to the end
        # regardless of how long ago Stop was pressed. A message not yet
        # reached is simply not in the ledger, same as any other
        # not-yet-run one, and a delta/re-run picks it up.
        refs = (self._scan_split_before_delivery(query) if self.settings.mail_only_with_links
                else self._iter_messages(query))
        workers = max(1, int(getattr(self.settings, "mail_workers", 1) or 1))
        try:
            if workers == 1:
                for ref in refs:
                    if shutdown_requested():
                        log.warning("[%s] stopping mail migration early -- "
                                   "signal received", self.source_user)
                        break
                    self._migrate_one_message(ref)
            else:
                with futures.ThreadPoolExecutor(max_workers=workers,
                                                thread_name_prefix="gmail") as pool:
                    pending: set = set()
                    for ref in refs:
                        if shutdown_requested():
                            log.warning("[%s] stopping mail migration early -- "
                                       "signal received", self.source_user)
                            break
                        # Bounded: a mailbox can be hundreds of thousands of
                        # messages, and submitting them all up front would hold
                        # every ref (and its futures) in memory at once.
                        if len(pending) >= workers * 4:
                            done, pending = futures.wait(
                                pending, return_when=futures.FIRST_COMPLETED)
                            for f in done:
                                f.result()
                        pending.add(pool.submit(self._migrate_one_message, ref))
                    for f in futures.as_completed(pending):
                        f.result()
        finally:
            if self.settings.mail_only_with_links:
                self._clear_split_scan()

        if shutdown_requested():
            self.stats["interrupted"] = True
            return dict(self.stats)
        if delta:
            self._replay_label_changes()
        self._save_history_marker(history_start)
        self._migrate_drafts()
        self._migrate_settings()
        return dict(self.stats)

    # -- label changes on mail already migrated (a Delta) -------------------
    # A Delta skips every email the ledger maps, so a label added on the source to an OLD email never reached the
    # target (a. -> b. P5.7, 12 Dec 2026: 27 of 30 label_add changes missing, the same in round a2). Gmail's history
    # feed names exactly those changes; each Gmail pass records where the source mailbox stood, and the next Delta
    # replays labels added or removed since then onto the mapped copies. An email put in the Trash is not carried: a
    # Delta does not delete on the target (only the Mirror proposes deletions, held for a person). One taken out of it
    # is: its copy would stay in the Trash, and Google deletes what is there after 30 days (lesson 243).

    def _source_history_id(self) -> str | None:
        try:
            return str(self._retry(lambda: self.src.users().getProfile(userId="me").execute()).get("historyId") or "") or None
        except Exception:      # noqa: BLE001 - no marker this pass; the next Delta names the gap
            return None

    def _history_table(self, conn) -> None:
        conn.execute("CREATE TABLE IF NOT EXISTS gmail_history_markers (source_user TEXT PRIMARY KEY, "
                     "history_id TEXT, at TEXT)")

    def _save_history_marker(self, history_id: str | None) -> None:
        if not history_id or self.settings.dry_run:
            return
        from db import utc_now
        with self.db.write() as conn:
            self._history_table(conn)
            conn.execute("INSERT OR REPLACE INTO gmail_history_markers VALUES (?,?,?)",
                         (self.source_user, history_id, utc_now()))

    def _history_marker(self) -> str | None:
        """Where the last Gmail pass left the source mailbox; else where the last one-to-one check read it."""
        for sql in ("SELECT history_id FROM gmail_history_markers WHERE source_user=?",
                    "SELECT source_history FROM verification_mail_checkpoints WHERE source_user=?"):
            try:
                row = self.db.conn.execute(sql, (self.source_user,)).fetchone()
            except Exception:      # noqa: BLE001 - the table is not there yet
                continue
            if row and str(row[0] or "").isdigit():
                return str(row[0])
        return None

    def _replay_label_changes(self) -> None:
        if self.settings.dry_run:
            return
        start = self._history_marker()
        if not start:
            log.warning("[%s] label changes on mail already migrated were not replayed: no history marker yet "
                        "(this pass records one)", self.source_user)
            self.stats["labels_unreplayed"] = "no marker"
            return
        records, token = [], None
        try:
            while not shutdown_requested():
                resp = self._retry(lambda t=token: self.src.users().history().list(
                    userId="me", startHistoryId=start, pageToken=t, maxResults=500,
                    historyTypes=["labelAdded", "labelRemoved"]).execute())
                records += resp.get("history", [])
                token = resp.get("nextPageToken")
                if not token:
                    break
        except Exception as exc:      # noqa: BLE001 - only an expired history (404) is expected here
            if status_of(exc) != 404 and "not found" not in str(exc).lower():
                raise
            log.warning("[%s] Gmail no longer keeps history from %s: label changes since then were not replayed",
                        self.source_user, start)
            self.stats["labels_unreplayed"] = "history expired"
            return
        done = 0
        for r in records:
            for kind, add in (("labelsAdded", True), ("labelsRemoved", False)):
                for e in r.get(kind, []):
                    tid = self.db.get_target_id(self.source_user, e["message"]["id"], "message")
                    mapped = self._map_label_ids([l for l in e.get("labelIds") or [] if l != "TRASH" or not add])
                    if not tid or not mapped:
                        continue
                    body = {"addLabelIds": mapped} if add else {"removeLabelIds": mapped}
                    try:
                        self._retry(lambda t=tid, b=body: self.tgt.users().messages().modify(
                            userId="me", id=t, body=b).execute())
                        done += 1
                    except (PermanentAPIError, RuntimeError) as exc:
                        self.db.log_audit(self.source_user, e["message"]["id"], "message_labels", "FAILED", str(exc)[:300])
        if done:
            self.stats["labels_replayed"] = done

    def run_settings(self) -> dict:
        """Labels and settings only, no message and no draft: the Gmail part of a run whose
        mail Google's DMS moves (mail_mode "dms"). Dropping the whole Gmail service there
        dropped signatures, filters, vacation and forwarding with it -- what a client of a
        similar tool lost on cutover day (yipl.com.np, Dec 2026)."""
        self.sync_labels()       # a filter's label must exist before the filter
        self._migrate_settings()
        return dict(self.stats)

    def _migrate_settings(self) -> None:
        # Filters and signatures both need gmail.settings.basic on both
        # tenants; skip entirely unless that grant was deliberately added.
        if self.settings.migrate_gmail_settings:
            # Forwarding addresses before filters: a filter that forwards is refused until its
            # address exists on the target. Filters and signatures count what a dry run would do;
            # the rest only write, so a dry run leaves them out (it switched an auto-reply on, lesson 204).
            if not self.settings.dry_run:
                self._migrate_forwarding()
            self._migrate_filters()
            self._migrate_signatures()
            if self.settings.dry_run:
                return
            self._migrate_language()
            self._migrate_vacation()
            self._migrate_imap_pop()
            self._migrate_delegates()

    # -- the settings that break a person's day -----------------------------
    #
    # Filters and signatures migrated; these four did not, and they are the
    # ones somebody notices on cutover morning. None of them produces an
    # error anywhere when it is missing -- the mailbox simply behaves
    # differently, and the user has no way to know why.
    #
    # Each is independent and each is best-effort: a tenant that has not
    # granted the settings scope, or has the feature switched off, must not
    # take out a migration that has already delivered the mail. They warn
    # with what to grant, exactly as _migrate_filters does.

    @staticmethod
    def _settings_has(svc, *names: str) -> bool:
        """Does this client's discovery document actually expose these?

        A missing method raises AttributeError, which is deliberately NOT in
        OPTIONAL_PASS_ERRORS -- catching it there would swallow real bugs in
        this file. But these four passes run AFTER the mail is delivered,
        and an older googleapiclient without delegates() must not take out a
        completed migration. Asked rather than caught.
        """
        settings = svc.users().settings()
        return all(hasattr(settings, n) for n in names)

    def _migrate_language(self) -> None:
        """Gmail's display language (settings.language, gmail.settings.basic). Not carried before
        9 Nov 2026, so a Nepali-language user met an English Gmail on cutover morning."""
        if not self._settings_has(self.src, "getLanguage") or not self._settings_has(self.tgt, "updateLanguage"):
            return
        try:
            lang = self._retry(lambda: self.src.users().settings().getLanguage(userId="me").execute())
            want = (lang or {}).get("displayLanguage")
            if not want or not self.db.setting_due(self.source_user, "gmail:language", want):
                return
            have = self._retry(lambda: self.tgt.users().settings().getLanguage(userId="me").execute())
            if (have or {}).get("displayLanguage") != want:
                self._retry(lambda: self.tgt.users().settings().updateLanguage(
                    userId="me", body={"displayLanguage": want}).execute())
                self.stats["language_migrated"] = 1
            self.db.setting_carried(self.source_user, "gmail:language", want)
        except OPTIONAL_PASS_ERRORS as exc:
            log.warning("[%s] Gmail display language not migrated: %s", self.source_user, exc)

    def _migrate_vacation(self) -> None:
        """The out-of-office responder, including its schedule."""
        if not self._settings_has(self.src, "getVacation") \
                or not self._settings_has(self.tgt, "updateVacation"):
            return
        try:
            v = self._retry(lambda: self.src.users().settings()
                            .getVacation(userId="me").execute())
        except OPTIONAL_PASS_ERRORS as exc:
            log.warning("[%s] could not read the vacation responder, NOT "
                        "migrated (needs gmail.settings.basic on the SOURCE): "
                        "%s", self.source_user, exc)
            return
        on, key = bool(v and v.get("enableAutoReply")), "gmail:vacation"
        text = lambda r: [r.get(k) or "" for k in ("responseSubject", "responseBodyHtml", "responseBodyPlainText")]
        if not self.db.setting_due(self.source_user, key, v if on else False):
            return
        if not on:
            # Off is the default on a new mailbox. But one an earlier pass switched on, off on the source since, would
            # go on answering after the cutover: the same text still on there is ours, and goes off (lesson 166). So is the
            # text Bitport put there, when the old one was given another before it was switched off (lesson 235).
            try:
                have = self._retry(lambda: self.tgt.users().settings().getVacation(userId="me").execute()) or {}
                same = [k for k in ("responseSubject", "responseBodyHtml", "responseBodyPlainText") if (v or {}).get(k)]
                ours = (same and all(have.get(k) == v[k] for k in same)) or (
                    self.db.mirror_fingerprint(self.source_user, f"setting:{key}")
                    and self.db.setting_due(self.source_user, key, False, text(have)))
                if have.get("enableAutoReply") and ours:
                    self._retry(lambda: self.tgt.users().settings().updateVacation(
                        userId="me", body={**have, "enableAutoReply": False}).execute())
                    self.stats["vacation_switched_off"] = 1
                self.db.setting_carried(self.source_user, key, False)
            except (*OPTIONAL_PASS_ERRORS, AttributeError) as exc:
                log.warning("[%s] could not see whether the vacation responder is still on: %s", self.source_user, exc)
            return
        try:
            put = self._retry(lambda: self.tgt.users().settings().updateVacation(
                userId="me", body=v).execute())
            self.stats["vacation_migrated"] = 1
            self.db.setting_carried(self.source_user, key, v, text(put or v))
        except OPTIONAL_PASS_ERRORS as exc:
            log.warning("[%s] vacation responder not migrated: %s",
                        self.source_user, exc)

    def _migrate_imap_pop(self) -> None:
        """IMAP and POP access.

        Worth more than it looks: a desktop client keeps working against the
        SOURCE after cutover, so the user sees mail arriving normally right
        up until the source is torn down -- and then loses a mailbox that
        appeared healthy the day before.
        """
        for name, getter, setter in (
            ("imap", "getImap", "updateImap"),
            ("pop", "getPop", "updatePop"),
        ):
            if not self._settings_has(self.src, getter) \
                    or not self._settings_has(self.tgt, setter):
                continue
            try:
                cur = self._retry(lambda g=getter: getattr(
                    self.src.users().settings(), g)(userId="me").execute())
            except OPTIONAL_PASS_ERRORS as exc:
                log.warning("[%s] could not read %s settings, NOT migrated: "
                            "%s", self.source_user, name, exc)
                continue
            if not self.db.setting_due(self.source_user, f"gmail:{name}", cur):
                continue
            try:
                self._retry(lambda st=setter, b=cur: getattr(
                    self.tgt.users().settings(), st)(
                        userId="me", body=b).execute())
                self.stats[f"{name}_migrated"] = 1
                self.db.setting_carried(self.source_user, f"gmail:{name}", cur)
            except OPTIONAL_PASS_ERRORS as exc:
                log.warning("[%s] %s settings not migrated: %s",
                            self.source_user, name, exc)

    def _migrate_forwarding(self) -> None:
        """Forwarding addresses, and the auto-forward rule that uses one.

        An address must be ADDED before auto-forwarding can point at it, so
        the order here is not cosmetic. Google also requires the target to
        verify a forwarding address it has not seen before, so these arrive
        pending rather than live -- which is the correct outcome: silently
        re-enabling forwarding to an outside address on a tenant somebody
        just migrated into would be a data-exfiltration path, not a feature.
        """
        if not self._settings_has(self.src, "forwardingAddresses") \
                or not self._settings_has(self.tgt, "forwardingAddresses"):
            return
        try:
            addrs = self._retry(lambda: self.src.users().settings()
                                .forwardingAddresses().list(userId="me")
                                .execute()).get("forwardingAddresses", [])
        except OPTIONAL_PASS_ERRORS as exc:
            log.warning("[%s] could not read forwarding addresses, NOT "
                        "migrated: %s", self.source_user, exc)
            return
        target_domain = (self.settings.target_domain or "").lower()
        source_domain = (self.settings.source_domain or "").lower()
        for addr in addrs:
            email = (addr.get("forwardingEmail") or "").lower()
            if email.rsplit("@", 1)[-1] == source_domain:
                email = (self.db.resolve_identity(email) or "").lower()
            # Google emails an address outside the target's own domain to verify it.
            # A migration must not mail anyone (a real client's run, 2026-10-04), so
            # an outside forwarding address is withheld and recorded, never created.
            if not email or email.rsplit("@", 1)[-1] != target_domain:
                self.db.log_audit(self.source_user, addr.get("forwardingEmail") or "",
                                  "forwarding", "SKIPPED_WOULD_EMAIL_OUTSIDER",
                                  "creating it makes Google email the address to verify it")
                continue
            key = f"gmail:forwarding:{(addr.get('forwardingEmail') or '').lower()}"
            if not self.db.setting_due(self.source_user, key, email):
                continue
            try:
                self._retry(lambda a=email: self.tgt.users().settings()
                            .forwardingAddresses().create(
                                userId="me", body={"forwardingEmail": a}
                            ).execute())
                self.stats["forwarding_addresses"] = \
                    self.stats.get("forwarding_addresses", 0) + 1
            except OPTIONAL_PASS_ERRORS as exc:
                if "alreadyExists" not in str(exc):      # else added by an earlier run of this user
                    # `addr`, not the lambda's `a`: live, this handler raised NameError
                    # on a 409 and took fiona's whole mail service down with it.
                    log.warning("[%s] forwarding address %s not migrated: %s",
                                self.source_user, addr.get("forwardingEmail"), exc)
                    continue
            self.db.setting_carried(self.source_user, key, email)
        if not self._settings_has(self.src, "getAutoForwarding"):
            return
        try:
            auto = self._retry(lambda: self.src.users().settings()
                               .getAutoForwarding(userId="me").execute())
        except OPTIONAL_PASS_ERRORS:
            return
        key, on = "gmail:auto_forwarding", bool(auto and auto.get("enabled"))
        if not self._settings_has(self.tgt, "updateAutoForwarding") \
                or not self.db.setting_due(self.source_user, key, auto if on else False):
            return
        try:
            if not on:
                # Switched off there since it was carried: ours goes off here too, or the copy forwards for good. One the
                # person set up here, to another address, stays.
                if self.db.mirror_fingerprint(self.source_user, f"setting:{key}"):
                    have = self._retry(lambda: self.tgt.users().settings().getAutoForwarding(userId="me").execute()) or {}
                    if have.get("enabled") and self.db.setting_due(
                            self.source_user, key, False, (have.get("emailAddress") or "").lower()):
                        self._retry(lambda: self.tgt.users().settings()
                                    .updateAutoForwarding(userId="me", body={"enabled": False}).execute())
                        self.stats["auto_forwarding_switched_off"] = 1
                    self.db.setting_carried(self.source_user, key, False)
                return
            # To the address created above: a colleague's old one is unknown on the target, and was refused (lesson 166).
            to = auto.get("emailAddress") or ""
            to = self.db.resolve_identity(to) or to
            self._retry(lambda: self.tgt.users().settings()
                        .updateAutoForwarding(userId="me", body={**auto, "emailAddress": to}).execute())
            self.stats["auto_forwarding"] = 1
            self.db.setting_carried(self.source_user, key, auto, to.lower())
        except OPTIONAL_PASS_ERRORS as exc:
            # Expected until the address is verified. Logged at info, not
            # warning: it is the documented behaviour, not a fault.
            log.info("[%s] auto-forwarding not enabled on the target (the "
                     "address usually needs verifying first): %s",
                     self.source_user, exc)

    def _migrate_delegates(self) -> None:
        """Mailbox delegation -- an assistant reading an executive's mail.

        The most damaging of these to lose. The delegate simply stops seeing
        the mailbox, no error is raised anywhere, and the person affected is
        rarely the person running the migration.

        Delegate addresses are remapped to the target domain the same way
        every other identity is: a delegation naming an address that no
        longer exists would be rejected, and silently dropping it is how
        this became invisible in the first place.
        """
        if not self._settings_has(self.src, "delegates") \
                or not self._settings_has(self.tgt, "delegates"):
            return
        try:
            delegates = self._retry(lambda: self.src.users().settings()
                                    .delegates().list(userId="me").execute()
                                    ).get("delegates", [])
        except OPTIONAL_PASS_ERRORS as exc:
            log.warning("[%s] could not read delegates, delegation NOT "
                        "migrated. Needs gmail.settings.sharing on the SOURCE. "
                        "Error: %s", self.source_user, exc)
            return
        for d in delegates:
            src_addr = d.get("delegateEmail") or ""
            # db.resolve_identity is what every other identity lookup in
            # this engine uses -- the signature rewriter and the sendAs
            # migration both go through it. Inventing a second mapping here
            # would be a second answer to the same question.
            tgt_addr = self.db.resolve_identity(src_addr)
            if not tgt_addr:
                log.warning("[%s] delegate %s has no target identity -- "
                            "delegation dropped", self.source_user, src_addr)
                self.stats["delegates_unmapped"] = \
                    self.stats.get("delegates_unmapped", 0) + 1
                continue
            # Given once: a delegate taken off the new mailbox since must not be let back into it.
            key = f"gmail:delegate:{src_addr.lower()}"
            if not self.db.setting_due(self.source_user, key, tgt_addr):
                continue
            try:
                self._retry(lambda a=tgt_addr: self.tgt.users().settings()
                            .delegates().create(
                                userId="me", body={"delegateEmail": a}
                            ).execute())
                self.stats["delegates"] = self.stats.get("delegates", 0) + 1
            except OPTIONAL_PASS_ERRORS as exc:
                if "alreadyExists" not in str(exc):      # else added by an earlier run (or mirror cycle) of this user
                    log.warning("[%s] delegate %s not migrated: %s",
                                self.source_user, tgt_addr, exc)
                    # Live: george's delegate had no target account yet (a run for one
                    # user) and was simply lost. Owed, like a share to that colleague --
                    # repair.reapply_owed_grants adds it once their account exists.
                    if "Invalid delegate" in str(exc):
                        self.db.log_audit(self.source_user, tgt_addr, "delegate",
                                          OWED_GRANT, str(exc))
                    continue
            self.db.setting_carried(self.source_user, key, tgt_addr)
        self._end_delegations({(d.get("delegateEmail") or "").lower() for d in delegates})

    def _end_delegations(self, still: set) -> None:
        """Who may no longer read the old mailbox may not read the new one either: only whom Bitport let in, or still owes
        it. Until lesson 235 they kept it for good, and nothing said so."""
        address = lambda who: (self.db.resolve_identity(who) or "").lower()
        kept = {address(who) for who in still}      # also under another address of theirs: a switch, a marriage
        for was in self.db.settings_carried(self.source_user, "gmail:delegate:"):
            who = address(was)
            if was in still or not ended_there(self.auth, self.db, self.settings, was):
                continue
            if who and who not in kept:
                try:
                    self._retry(lambda a=who: self.tgt.users().settings().delegates().delete(
                        userId="me", delegateEmail=a).execute())
                    self.stats["delegates_removed"] = self.stats.get("delegates_removed", 0) + 1
                except OPTIONAL_PASS_ERRORS as exc:
                    if status_of(exc) != 404 and "notFound" not in str(exc):      # else taken off there too
                        log.warning("[%s] %s may no longer read the old mailbox, and could not be taken off the new one: %s",
                                    self.source_user, who, exc)
                        continue
            self.db.setting_forgotten(self.source_user, f"gmail:delegate:{was}")
        for (who,) in self.db.conn.execute("SELECT item_id FROM audit_log WHERE source_user=? AND item_type='delegate' "
                                           "AND status=?", (self.source_user, OWED_GRANT)).fetchall():
            if who.lower() not in kept and ended_there(self.auth, self.db, self.settings, who):
                self.db.log_audit(self.source_user, who, "delegate", "REMOVED_ON_SOURCE", "the source no longer lets them in")

    # -- signatures --------------------------------------------------------
    def _rewrite_identities(self, html: str) -> str:
        """
        Rewrite source-tenant addresses inside a signature to their target
        equivalents.

        Only addresses with an explicit identity_map entry are touched. A
        blunter "replace the domain everywhere" would also rewrite things it
        shouldn't -- a support address, a customer's address, a URL that
        happens to contain the domain -- so unmapped text is left exactly as
        written and reported instead.
        """
        if not html:
            return html
        for row in self.db.all_identities():
            src, tgt = row["source_email"], row["target_email"]
            if src and tgt and src.lower() in html.lower():
                # Case-insensitive replace, preserving everything else.
                html = re.sub(re.escape(src), tgt, html, flags=re.IGNORECASE)
        return html

    def _migrate_signatures(self) -> None:
        try:
            src_entries = self._retry(
                lambda: self.src.users().settings().sendAs().list(userId="me").execute()
            ).get("sendAs", [])
        except OPTIONAL_PASS_ERRORS as exc:
            log.warning(
                "[%s] could not read send-as settings, signatures NOT migrated. "
                "This needs gmail.settings.basic on the SOURCE tenant. Error: %s",
                self.source_user, exc,
            )
            # On the record, not only in a log: a lost signature is what a user notices first.
            self.db.log_audit(self.source_user, "sendas:*", "signature", "FAILED",
                              f"source send-as settings unreadable: {exc}"[:300])
            return

        try:
            tgt_entries = self._retry(
                lambda: self.tgt.users().settings().sendAs().list(userId="me").execute()
            ).get("sendAs", [])
        except OPTIONAL_PASS_ERRORS as exc:
            log.warning(
                "[%s] could not read target send-as settings, signatures NOT "
                "migrated. This needs gmail.settings.basic on the TARGET "
                "tenant. Error: %s", self.source_user, exc,
            )
            self.db.log_audit(self.source_user, "sendas:*", "signature", "FAILED",
                              f"target send-as settings unreadable: {exc}"[:300])
            return
        # Both read this time: an earlier run's "send-as settings unreadable" sat under sendas:*, a key no alias row
        # ever writes, and read as a failure for good (lesson 121). Same key, so this row replaces it.
        earlier = self.db.get_audit(self.source_user, "sendas:*", "signature")
        if earlier is not None and earlier["status"] == "FAILED" and not self.settings.dry_run:
            self.db.log_audit(self.source_user, "sendas:*", "signature", "SUCCESS", "send-as settings read on both tenants")

        tgt_by_email = {(e.get("sendAsEmail") or "").lower(): e for e in tgt_entries}

        for entry in src_entries:
            signature = entry.get("signature") or ""
            # The sender name ("Genius Designs") rides along: Gmail shows the account's own name otherwise
            # (designzgenius -> d., 12 Dec 2026: the name was set on the source, empty on the target).
            name = entry.get("displayName") or ""
            if not signature and not name:
                continue
            src_email = entry.get("sendAsEmail") or ""

            # The primary send-as is the user themselves, so it maps to the
            # target user regardless of what the address happens to be.
            if entry.get("isPrimary"):
                target_email = self.target_user
            else:
                target_email = self.db.resolve_identity(src_email) or src_email

            tgt_entry = tgt_by_email.get(target_email.lower())
            if not tgt_entry:
                # A send-as alias cannot simply be created: Google requires the
                # owner to confirm it by email first, which a migration cannot
                # do on their behalf.
                self.db.log_audit(
                    self.source_user, f"sendas:{src_email}", "signature",
                    "SKIPPED_ALIAS_NOT_ON_TARGET",
                    f"no send-as entry for {target_email} on the target; "
                    f"aliases need owner verification before a signature can "
                    f"be attached",
                )
                self.stats["signatures_skipped"] = \
                    self.stats.get("signatures_skipped", 0) + 1
                continue

            rewritten = self._rewrite_identities(signature)
            # Drive links too: a signature logo hosted on Drive (`docs.google.com/uc?id=...`, found in
            # hundreds of account 3's emails, 9 Nov 2026) would otherwise point at the source for good.
            if self.settings.rewrite_drive_links:
                from link_rewrite import rewrite_text
                rewritten, moved = rewrite_text(rewritten, self._drive_link_target)
                if moved:
                    self.stats["signature_links_rewritten"] = self.stats.get("signature_links_rewritten", 0) + moved

            # Gmail refuses a signature over its size limit outright, and a pasted logo is a data:
            # URI of tens of thousands of characters -- the whole signature was then lost. Keep the
            # text, drop only the embedded image, and list it for the user to re-add as a linked
            # image (what a similar tool did for 10 of yipl.com.np's 55 users, Dec 2026).
            dropped = 0
            if len(rewritten) > SIGNATURE_MAX_CHARS:
                rewritten, dropped = _DATA_IMG.subn("", rewritten)
            item = f"sendas:{src_email}"
            # Carried once, it is the person's own: written again only when the old account's changed, or its address did
            # (a domain switch makes a new primary address with no signature, lesson 89), and never over one they have
            # made here since. An empty one is always filled: a lost signature is what people notice first.
            body = {}
            for field, value in (("signature", rewritten if signature else ""), ("displayName", name)):
                have, key = tgt_entry.get(field) or "", f"gmail:{field}:{src_email}"
                if value and (not have.strip() or self.db.setting_due(
                        self.source_user, key, [value, target_email], _seen(have))):
                    if field == "displayName" and have == value:
                        if not self.settings.dry_run:
                            self.db.setting_carried(self.source_user, key, [value, target_email], _seen(have))
                    else:
                        body[field] = value
            if not body:
                continue
            if self.settings.dry_run:
                log.info("[DRY RUN] would set signature on %s", target_email)
                self.stats["signatures"] = self.stats.get("signatures", 0) + 1
                continue
            try:
                result = self._retry(lambda: self.tgt.users().settings().sendAs().patch(
                    userId="me", sendAsEmail=target_email, body=body,
                ).execute())
            except (PermanentAPIError, RuntimeError) as exc:
                self.db.log_audit(self.source_user, item, "signature", "FAILED", str(exc))
                self.stats["signatures_failed"] = \
                    self.stats.get("signatures_failed", 0) + 1
                continue
            # Read back from the reply (no extra call): Gmail sanitises a signature and can keep
            # nothing of it, which used to be recorded as a success.
            if "signature" in body and rewritten.strip() and not (result or {}).get("signature", "").strip():
                self.db.log_audit(self.source_user, item, "signature", "FAILED",
                                  "Gmail accepted the signature but kept none of it")
                self.stats["signatures_failed"] = self.stats.get("signatures_failed", 0) + 1
                continue
            for field, value in body.items():
                self.db.setting_carried(self.source_user, f"gmail:{field}:{src_email}", [value, target_email],
                                        _seen((result or {}).get(field) or value))
            if "signature" in body and dropped:
                self.db.log_audit(self.source_user, item, "signature", "SKIPPED_SIGNATURE_IMAGE_TOO_LARGE",
                                  f"text set; {dropped} embedded image(s) over Gmail's {SIGNATURE_MAX_CHARS:,}-"
                                  f"character limit removed -- re-add as a linked image (Gmail -> Settings -> "
                                  f"Signature -> Insert image -> web address)")
                self.stats["signature_images_dropped"] = self.stats.get("signature_images_dropped", 0) + dropped
            else:
                self.db.log_audit(self.source_user, item, "signature", "SUCCESS")
            self.stats["signatures"] = self.stats.get("signatures", 0) + 1

    # -- drafts ------------------------------------------------------------
    def _iter_drafts(self):
        token, seen = None, set()
        while True:
            self.limiter.acquire()
            # includeSpamTrash: a draft in the Trash is still the user's (and the tally
            # counts it); live, 13 trashed drafts were skipped as messages and never listed.
            resp = self._retry(lambda t=token: self.src.users().drafts().list(
                userId="me", maxResults=100, pageToken=t, includeSpamTrash=True,
            ).execute())
            token = next_page_token(resp, token, seen, "Gmail draft inventory")
            for d in resp.get("drafts", []):
                yield d
            if not token:
                return

    def _draft_edited(self, did: str, copy: str, version: str) -> bool:
        """Has the person changed this draft on the source since its copy was made, and left the copy alone? Gmail gives
        an edited draft a new message id and keeps the draft id. A copy older than that record is judged by when each
        side was last saved: Gmail dates a draft by its last save, a copy by the moment it was made (read live on
        infinex, 29 Dec 2026)."""
        kept = self.db.mirror_fingerprint(self.source_user, f"draft:{did}") or {}
        if kept.get("revision") == version:
            return False
        made = self.db.mapped_at(self.source_user, did, "draft")

        def saved(svc, draft: str) -> tuple[str, float]:
            m = self._retry(lambda: svc.users().drafts().get(
                userId="me", id=draft, format="minimal").execute()).get("message") or {}
            return m.get("id"), int(m.get("internalDate") or 0) / 1000
        try:
            if not kept.get("revision") and saved(self.src, did)[1] <= made:
                self.db.put_mirror_fingerprint(self.source_user, f"draft:{did}", revision=version)
                return False
            now, at = saved(self.tgt, copy)
        except (PermanentAPIError, RuntimeError):      # not readable now, or sent or deleted in the new account
            return False
        touched = now != kept["tgt_version"] if kept.get("tgt_version") else at > made + 60
        if touched:
            log.info("[%s] draft %s changed on both sides: the copy stays as the person has it", self.source_user, did)
            return False
        return True

    def _migrate_drafts(self) -> set[str]:
        """Every draft the source lists: created on the target, or written into the same copy again when the person has
        edited it since. Returns the ids listed."""
        listed = set()
        for ref in self._iter_drafts():
            did = ref["id"]
            listed.add(did)
            copy = self.db.get_target_id(self.source_user, did, "draft")
            if copy and not self._draft_edited(did, copy, (ref.get("message") or {}).get("id")):
                self.stats["drafts_skipped"] += 1
                continue
            done = "drafts_updated" if copy else "drafts_inserted"

            try:
                full = self._retry(lambda d=did: self.src.users().drafts().get(
                    userId="me", id=d, format="raw",
                ).execute())
            except (PermanentAPIError, RuntimeError) as exc:
                self.db.log_audit(self.source_user, did, "draft", "FAILED", str(exc))
                self.stats["drafts_failed"] += 1
                continue

            raw = (full.get("message") or {}).get("raw", "")
            if not isinstance(raw, str):
                raw = raw.decode()
            raw = _ascii_headers(raw)
            approx_bytes = (len(raw) * 3) // 4   # see the messages path above

            if self.settings.dry_run:
                log.info("[DRY RUN] would %s draft from %s", "update the copy of" if copy else "create a", did)
                self.stats[done] += 1
                continue

            body: dict = {"message": {}}
            media = None
            path = None
            if approx_bytes > LARGE_MESSAGE_THRESHOLD:
                path = os.path.join(self.settings.scratch_dir, uuid.uuid4().hex)
                os.makedirs(self.settings.scratch_dir, exist_ok=True)
                with open(path, "wb") as fh:
                    fh.write(base64.urlsafe_b64decode(raw))
                media = MediaFileUpload(path, mimetype="message/rfc822", resumable=True)
            else:
                body["message"]["raw"] = raw

            def write(b=body, md=media, into=copy):
                drafts = self.tgt.users().drafts()
                return (drafts.update(userId="me", id=into, body=b, media_body=md) if into else
                        drafts.create(userId="me", body=b, media_body=md)).execute()
            try:
                result = self._retry(write)
            except (PermanentAPIError, RuntimeError) as exc:
                self.db.log_audit(self.source_user, did, "draft", "FAILED", str(exc))
                self.stats["drafts_failed"] += 1
                continue
            finally:
                if path:
                    try:
                        os.remove(path)
                    except OSError:
                        pass

            if not copy:
                self.db.record_mapping(self.source_user, did, result["id"], "draft")
            self.db.put_mirror_fingerprint(self.source_user, f"draft:{did}", deleted=0,
                                           revision=(full.get("message") or {}).get("id"),
                                           tgt_version=(result.get("message") or {}).get("id"))
            note = ""
            if "TRASH" in ((full.get("message") or {}).get("labelIds") or []):
                tmid = (result.get("message") or {}).get("id")
                try:
                    self._retry(lambda m=tmid: self.tgt.users().messages().trash(
                        userId="me", id=m).execute())
                    note = "in the Trash, as on the source"
                except Exception as exc:      # noqa: BLE001 - the draft itself landed
                    note = f"could not put it in the Trash: {str(exc)[:120]}"
            self.db.log_audit(self.source_user, did, "draft", "SUCCESS", note,
                              bytes_moved=approx_bytes)
            self.stats[done] += 1
        return listed

    # -- filters -------------------------------------------------------------
    def _existing_filter(self, body: dict) -> str | None:
        """The target's filter with these criteria and actions, if there is one."""
        def norm(b: dict) -> str:
            return json.dumps({"criteria": b.get("criteria") or {}, "action": {
                k: sorted(v) if isinstance(v, list) else v for k, v in (b.get("action") or {}).items()}}, sort_keys=True)
        try:
            have = self._retry(lambda: self.tgt.users().settings().filters().list(userId="me").execute()).get("filter", [])
        except (PermanentAPIError, RuntimeError):
            return None
        want = norm(body)
        return next((f["id"] for f in have if norm(f) == want), None)

    # Criteria (from/to/subject/query/...) are copied verbatim, not identity-
    # mapped: a criteria string can combine multiple conditions in ways that
    # aren't safe to pattern-match and rewrite. Only the add/remove label
    # actions go through the same label mapping messages use.
    def _migrate_filters(self) -> None:
        try:
            filters = self._retry(
                lambda: self.src.users().settings().filters().list(userId="me").execute()
            ).get("filter", [])
        except OPTIONAL_PASS_ERRORS as exc:
            log.warning(
                "[%s] could not read filters, filters NOT migrated. This needs "
                "gmail.settings.basic granted on the SOURCE tenant's Admin "
                "Console. Error: %s", self.source_user, exc,
            )
            return

        for f in filters:
            fid = f["id"]
            if self.db.get_target_id(self.source_user, fid, "filter"):
                self.stats["filters_skipped"] += 1
                continue

            src_action = f.get("action") or {}
            action: dict = {}
            if "addLabelIds" in src_action:
                action["addLabelIds"] = self._map_label_ids(src_action["addLabelIds"])
            if "removeLabelIds" in src_action:
                action["removeLabelIds"] = self._map_label_ids(src_action["removeLabelIds"])
            if src_action.get("forward"):
                # A colleague's old address becomes their new one; Gmail refuses a filter whose
                # forwarding address the target has not got, so anything else is listed for a
                # person to re-create, never created with a dead address.
                fwd = src_action["forward"].lower()
                fwd = (self.db.resolve_identity(fwd) or fwd).lower()
                if fwd.rsplit("@", 1)[-1] != (self.settings.target_domain or "").lower():
                    self.db.log_audit(self.source_user, fid, "filter", "SKIPPED_FILTER_FORWARD_UNVERIFIED",
                                      f"forwards to {src_action['forward']}, an address the target must verify "
                                      f"by email first; re-create it in Gmail -> Settings -> Filters")
                    self.stats["filters_skipped"] += 1
                    continue
                action["forward"] = fwd

            body = {"criteria": f.get("criteria", {}), "action": action}
            if not any(action.values()):
                # Gmail strips a filter's label action when that label is deleted and keeps the filter,
                # which then does nothing -- and the API refuses to create one ("Filter doesn't have any
                # actions", 400). Nothing to carry (a. -> b., 23 Nov 2026: c05's two, incident 264).
                self.db.log_audit(self.source_user, fid, "filter", "SKIPPED_FILTER_NO_ACTION",
                                  "the source filter has no action (its label was deleted); nothing to copy")
                self.stats["filters_skipped"] += 1
                continue

            if self.settings.dry_run:
                log.info("[DRY RUN] would create filter %s", fid)
                self.stats["filters_inserted"] += 1
                continue

            try:
                result = self._retry(lambda b=body: self.tgt.users().settings().filters().create(
                    userId="me", body=b,
                ).execute())
            except (PermanentAPIError, RuntimeError) as exc:
                # "Filter already exists" (400 failedPrecondition): a wipe empties mail and labels
                # but not a mailbox's filters, so a re-migration meets them (10 Nov 2026: 17 failures
                # on 6 users). The filter is there: map it and count it as done.
                existing = self._existing_filter(body) if "already exists" in str(exc) else None
                if existing:
                    self.db.record_mapping(self.source_user, fid, existing, "filter")
                    self.db.log_audit(self.source_user, fid, "filter", "SUCCESS", "already on the target; adopted")
                    self.stats["filters_skipped"] += 1
                    continue
                self.db.log_audit(self.source_user, fid, "filter", "FAILED", str(exc))
                self.stats["filters_failed"] += 1
                continue

            self.db.record_mapping(self.source_user, fid, result["id"], "filter")
            self.db.log_audit(self.source_user, fid, "filter", "SUCCESS")
            self.stats["filters_inserted"] += 1
        self._drop_ended_filters({f["id"] for f in filters})

    def _drop_ended_filters(self, still: set) -> None:
        """A filter deleted in the old mailbox; Gmail's own edit of one is this and a new one. Until lesson 235 the copy
        went on archiving or deleting new mail by the old rule, beside the new one."""
        ended = {s: t for s, t in self.db.mapped_ids(self.source_user, ("filter",)).items() if s not in still}
        if not ended or self.settings.dry_run:
            return
        try:
            there = {f["id"]: f for f in self._retry(
                lambda: self.tgt.users().settings().filters().list(userId="me").execute()).get("filter", [])}
        except OPTIONAL_PASS_ERRORS as exc:
            log.warning("[%s] could not read the new mailbox's filters: %s", self.source_user, exc)
            return
        kept = {t for s, t in self.db.mapped_ids(self.source_user, ("filter",)).items() if s in still}
        for sid, tid in ended.items():
            row = self.db.get_audit(self.source_user, sid, "filter")
            # One that was there before Bitport's may be the person's own.
            theirs = keeps(self.settings) and row is not None and "adopted" in (row["error_message"] or "")
            if tid in there and tid not in kept and not theirs:
                try:
                    self._retry(lambda i=tid: self.tgt.users().settings().filters().delete(userId="me", id=i).execute())
                except OPTIONAL_PASS_ERRORS as exc:
                    log.warning("[%s] filter %s is gone from the old mailbox and could not be deleted here: %s",
                                self.source_user, tid, exc)
                    continue
                self.stats["filters_removed"] = self.stats.get("filters_removed", 0) + 1
            self.db.forget_mapping(self.source_user, sid, "filter")
            self.db.log_audit(self.source_user, sid, "filter", "REMOVED_ON_SOURCE", json.dumps(
                {k: (there.get(tid) or {}).get(k) for k in ("criteria", "action")}, sort_keys=True))      # to make it again by hand
