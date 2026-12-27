"""
restore.py -- restore mail from a backup into a person's Gmail (phase 1 of docs/tasks/backup-restore.md): mbox
(Google Takeout, Thunderbird, Apple Mail), EML, EMLX, Maildir and cPanel backups, alone, in a folder, or inside a zip
or tar(.gz). It replaces GAM and GYB for restores; Bitport calls neither.

  Reading   every file by its content, never its name; an archive one member at a time, never unpacked
  Writing   Gmail's messages.insert with the message's own date (internalDateSource=dateHeader): no spam scan and no
            filters, through the rate limiter and a retry that adopts a copy that did land
  Labels    Inbox, Sent and Trash to Gmail's own; Junk and Spam to "Restored/Junk", never SPAM (Gmail deletes spam
            after 30 days); Archive and All mail to no label; any other folder to a nested label; Takeout's
            X-Gmail-Labels as they are. Unread and starred to UNREAD and STARRED; drafts through drafts.create
  Twice     each message keyed by its Message-ID (a SHA-256 of its bytes when it has none): a rerun skips what was
            restored and, unless --no-skip-present, what the mailbox already holds; a second copy in the same backup
            only adds its labels to the first
  Report    per folder: restored, already there, a second copy, too big, broken -- never dropped silently -- and each
            label's count on the target against the backup's; subjects only in the report
            (logs/reports/<account>/restore-<time>.json, root-only), never in a log

The ledger keeps what was restored in its own table (restore_items), so no migration check reads it.

  python restore.py --account-id 13 --path /var/lib/bitport/restore/13/info.mbox --to info@i.example.com [--apply]
  python restore.py --account-id 13 --path cpmove-x.tar.gz [--apply]      # cPanel: each mailbox through the user map
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import os
import plistlib
import re
import sys
import tarfile
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from email.header import decode_header, make_header
from email.parser import BytesHeaderParser

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_BYTES = 150 * 2**20            # Gmail's limit for one message (the messages.insert/import references)
BODY_BYTES = 5 * 2**20             # up to this, the message goes as `raw` in the body; above it, a resumable upload
JUNK_LABEL = "Restored/Junk"
SYSTEM = {"inbox": "INBOX", "sent": "SENT", "sent items": "SENT", "sent mail": "SENT", "sent messages": "SENT",
          "trash": "TRASH", "deleted items": "TRASH", "deleted messages": "TRASH", "bin": "TRASH",
          "starred": "STARRED", "important": "IMPORTANT"}
# Names Gmail keeps for its own labels: a user label cannot be one or sit under one.
RESERVED = {"inbox", "spam", "trash", "unread", "starred", "important", "sent", "draft", "drafts", "chat"}
JUNK = {"junk", "spam", "junk e-mail", "junk email", "bulk mail"}
ARCHIVE = {"archive", "archives", "all mail", "archived", "all mail including spam and trash"}
DRAFTS = {"drafts", "draft"}
TAKEOUT = {"inbox": "INBOX", "sent": "SENT", "trash": "TRASH", "starred": "STARRED", "unread": "UNREAD",
           "important": "IMPORTANT", "category personal": "CATEGORY_PERSONAL", "category social": "CATEGORY_SOCIAL",
           "category promotions": "CATEGORY_PROMOTIONS", "category updates": "CATEGORY_UPDATES",
           "category forums": "CATEGORY_FORUMS", "opened": None, "archived": None, "drafts": None, "draft": None,
           "spam": JUNK_LABEL, "chat": "Restored/Chat"}
FOLDER_LABELS = {"INBOX", "SENT", "TRASH"}     # Gmail's own labels a folder becomes; UNREAD, STARRED are state
SCHEMA = ("CREATE TABLE IF NOT EXISTS restore_items (target TEXT NOT NULL, key TEXT NOT NULL, target_id TEXT, "
          "folder TEXT, status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', at TEXT NOT NULL, "
          "PRIMARY KEY (target, key))")


@dataclass
class Item:
    raw: bytes
    folder: str = ""
    flags: frozenset = frozenset({"read"})     # read, starred, draft, deleted
    labels: tuple = ()                         # Takeout's X-Gmail-Labels, when it has them
    mailbox: str = ""                          # a multi-mailbox backup's own address (cPanel); "" for one person's
    ref: str = ""                              # where in the backup: a member and an offset, never content


# -- reading ---------------------------------------------------------------------------------------------------------
_MAIL_HEADER = re.compile(rb"^(?:from|to|cc|subject|date|message-id|received|x-received|return-path|delivered-to|"
                          rb"mime-version|reply-to|sender|dkim-signature|arc-[a-z-]+|authentication-results|"
                          rb"x-gm-thrid|x-gmail-labels|x-mozilla-status|x-original-to):", re.I | re.M)


def sniff(head: bytes) -> str:
    if head.startswith(b"PK\x03\x04"):
        return "zip"
    if head[:2] == b"\x1f\x8b":
        return "gzip"
    if head[:6] == b"7z\xbc\xaf\x27\x1c":
        return "7z"
    if head[257:262] == b"ustar":
        return "tar"
    if head.startswith(b"!BDN"):
        return "pst"
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        return "msg"
    if head.startswith(b"From "):
        return "mbox"
    if re.match(rb"\d+[ \t]*\r?\n", head):
        return "emlx"
    if re.match(rb"[A-Za-z0-9-]+:", head) and _MAIL_HEADER.search(head):
        return "eml"      # "word:" alone also opens a vCard, an iCalendar file and any YAML (lesson 159)
    return "other"


def _headers(raw: bytes):
    return BytesHeaderParser().parsebytes(raw)


def _text(value) -> str:
    try:
        return str(make_header(decode_header(str(value or ""))))
    except Exception:      # noqa: BLE001 - a badly encoded header is shown as it is
        return str(value or "")


def _mbox_item(lines: list[bytes], folder: str, ref: str) -> Item:
    if lines and not lines[-1].strip():
        lines = lines[:-1]                   # the blank line before the next "From " belongs to the mbox, not the mail
    raw = b"".join(lines)
    h = _headers(raw)
    flags = {"read"}
    if h.get("X-Mozilla-Status"):            # Thunderbird: 0x1 read, 0x4 flagged, 0x8 deleted
        try:
            n = int(str(h["X-Mozilla-Status"]).strip(), 16)
            flags = {f for f, bit in (("read", 1), ("starred", 4), ("deleted", 8)) if n & bit}
        except ValueError:
            pass
    elif h.get("Status") is not None:        # Apple Mail and mutt: R read; X-Status F flagged, D deleted
        flags = {"read"} if "R" in str(h["Status"]) else set()
    xs = str(h.get("X-Status") or "")
    flags |= {"starred"} if "F" in xs else set()
    flags |= {"deleted"} if "D" in xs else set()
    labels = tuple(next(csv.reader([_text(h["X-Gmail-Labels"])], skipinitialspace=True))) if h.get("X-Gmail-Labels") else ()
    if labels:
        flags = {"read"} - ({"read"} if any(l.lower() == "unread" for l in labels) else set())
    return Item(raw=raw, folder=folder, flags=frozenset(flags), labels=labels, ref=ref)


_QUOTED = re.compile(rb"^>(>*From )")


def read_mbox(fh, folder: str = "", ref: str = ""):
    """One message per "From " line (after a blank line or at the start). mboxrd and mboxo quoting both undone the
    same way: one '>' off each '>From ' line."""
    lines, at, offset = None, 0, 0
    for line in fh:
        if line.startswith(b"From ") and (lines is None or not lines or not lines[-1].strip()):
            if lines is not None:
                yield _mbox_item(lines, folder, f"{ref}@{at}")
            lines, at = [], offset
        elif lines is not None:
            lines.append(_QUOTED.sub(rb"\1", line))
        offset += len(line)
    if lines:
        yield _mbox_item(lines, folder, f"{ref}@{at}")


def read_emlx(data: bytes, folder: str = "", ref: str = "") -> Item:
    """Apple Mail: a byte count, that many bytes of message, then a plist (flags: bit 0 read, 1 deleted, 4 flagged,
    6 draft)."""
    first, _, rest = data.partition(b"\n")
    n = int(first.strip())
    flags = {"read"}
    try:
        f = int(plistlib.loads(rest[n:]).get("flags", 1))
        flags = {name for name, bit in (("read", 1), ("deleted", 2), ("starred", 16), ("draft", 64)) if f & bit}
    except Exception:      # noqa: BLE001 - no readable plist: the message still restores, as read
        pass
    return Item(raw=rest[:n], folder=folder, flags=frozenset(flags), ref=ref)


def _imap_utf7(name: str) -> str:
    """Maildir++ folder names are IMAP's modified UTF-7 ('&AOk-t&AOk-' is 'été')."""
    def one(m):
        s = m.group(1)
        return "&" if not s else base64.b64decode(s.replace(",", "/") + "=" * (-len(s) % 4)).decode("utf-16-be")
    return re.sub(r"&([A-Za-z0-9+,]*)-", one, name)


def _maildir_flags(name: str, sub: str) -> frozenset:
    if sub == "new":
        return frozenset()
    tags = name.rsplit(":2,", 1)[1] if ":2," in name else ""
    return frozenset(f for f, c in (("read", "S"), ("starred", "F"), ("draft", "D"), ("deleted", "T")) if c in tags)


# cPanel: .../mail/<domain>/<box>/[.<Folder>/](cur|new)/<file>; the account's own mailbox is .../mail/[.<Folder>/]...
_CPANEL = re.compile(r"(?:^|/)mail/(?:(?P<domain>[^/.][^/]*\.[^/]+)/(?P<box>[^/.][^/]*)/)?"
                     r"(?:\.(?P<folder>[^/]+)/)?(?P<sub>cur|new)/(?P<name>[^/]+)$")
_MAILDIR = re.compile(r"(?:^|/)(?:\.(?P<folder>[^/]+)/)?(?P<sub>cur|new)/(?P<name>[^/]+)$")
_SKIP = re.compile(r"(?:^|/)(?:dovecot[^/]*|courier[^/]*|maildirfolder|subscriptions|\.DS_Store)$")


def _folder_of(name: str, file_is_folder: bool = False) -> str:
    """A message's folder from where it sits: Apple's 'X.mbox', Thunderbird's 'X.sbd' and plain directories, with
    Takeout's own wrappers left out."""
    parts = [p for p in name.replace("\\", "/").split("/") if p not in ("", ".")]
    stem = parts.pop() if parts else ""
    if file_is_folder:
        parts.append(re.sub(r"\.mbox$", "", stem))
    boxes = [p[:-5] for p in parts if p.endswith(".mbox")]
    if boxes:
        return "/".join(boxes)
    return "/".join(re.sub(r"\.sbd$", "", p) for p in parts if p not in ("Takeout", "Mail", "Messages", "Data"))


CPANEL_OWN = "(the cPanel account's own mailbox)"


def _member(name: str, fh, counts: dict):
    """The messages of one file of a backup (a member of an archive, or a file under a folder), read as a stream:
    an mbox of any size is never held whole."""
    if _SKIP.search(name):
        return
    m = _CPANEL.search(name) or _MAILDIR.search(name)
    if m:
        d = m.groupdict()
        folder = "/".join(_imap_utf7(p) for p in (d.get("folder") or "").split(".")) or "Inbox"
        box = f"{d['box']}@{d['domain']}" if d.get("box") else CPANEL_OWN if m.re is _CPANEL else ""
        yield Item(raw=fh.read(), folder=folder, flags=_maildir_flags(d["name"], d["sub"]), mailbox=box, ref=name)
        return
    if not hasattr(fh, "peek"):
        fh = io.BufferedReader(fh)
    kind = sniff(fh.peek(512)[:512])
    if kind == "mbox":
        yield from read_mbox(fh, _folder_of(name, file_is_folder=True), name)
    elif kind in ("eml", "emlx"):
        data, folder = fh.read(), _folder_of(name)
        yield read_emlx(data, folder, name) if kind == "emlx" else Item(raw=data, folder=folder, ref=name)
    else:
        counts[kind] = counts.get(kind, 0) + 1          # an index, a PST (phase 2), something else: counted, not read


def _hard_links(path: str, links: dict, counts: dict):
    """The files a tar holds as hard links (Dovecot keeps a message copied to a second folder as one): their bytes are
    in another member, so the archive is streamed once more for those. Left out, the copy was dropped unsaid."""
    if not links:
        return
    with tarfile.open(path, "r|*") as t:
        for m in t:
            names = links.pop(m.name, None) if m.isfile() else None
            if names:
                data = t.extractfile(m).read()
                for name in names:
                    yield from _member(name, io.BytesIO(data), counts)
    for names in links.values():
        counts["hard link to a missing file"] = counts.get("hard link to a missing file", 0) + len(names)


def read_backup(path: str, counts: dict | None = None):
    """Every message of a backup: a file (mbox, EML, EMLX, a zip, a tar or a gzip of one) or a folder (Maildir,
    a folder of EML, an unpacked cPanel backup). `counts` gathers what was not mail, by kind."""
    counts = {} if counts is None else counts
    if os.path.isdir(path):
        for root, dirs, files in os.walk(path):
            dirs.sort()
            for f in sorted(files):
                full = os.path.join(root, f)
                with open(full, "rb") as fh:
                    yield from _member(os.path.relpath(full, path), fh, counts)
        return
    with open(path, "rb") as fh:
        kind = sniff(fh.read(512))
    if kind == "zip":
        with zipfile.ZipFile(path) as z:
            for info in z.infolist():
                if not info.is_dir():
                    with z.open(info) as fh:
                        yield from _member(info.filename, fh, counts)
        return
    if kind in ("tar", "gzip"):
        try:
            seen, links = False, {}
            with tarfile.open(path, "r|*") as t:          # a stream: one member at a time, in the archive's order
                for m in t:
                    seen = True
                    if m.isfile():
                        yield from _member(m.name, t.extractfile(m), counts)
                    elif m.islnk():
                        links.setdefault(m.linkname, []).append(m.name)
            yield from _hard_links(path, links, counts)
            return
        except tarfile.ReadError:
            if kind == "tar" or seen:                      # a broken tar is an error, never read as one file
                raise
        import gzip                                        # a gzip of one file, not of a tar
        with gzip.open(path, "rb") as fh:
            yield from _member(re.sub(r"\.gz$", "", os.path.basename(path)), fh, counts)
        return
    with open(path, "rb") as fh:
        yield from _member(os.path.basename(path), fh, counts)


# -- what a message becomes in Gmail ----------------------------------------------------------------------------------
def _user_label(name: str) -> str:
    """'Inbox/Clients' needs a parent label 'Inbox', which Gmail refuses: such a folder goes under Restored/."""
    return f"Restored/{name}" if name.split("/")[0].strip().lower() in RESERVED else name


def placement(item: Item) -> tuple[set, list, bool]:
    """(Gmail's own label ids, user label names, whether it is a draft)."""
    system, user, draft = set(), [], "draft" in item.flags
    if item.labels:
        for name in item.labels:
            low = name.strip().lower()
            if low in ("drafts", "draft"):
                draft = True
            elif low in TAKEOUT:
                v = TAKEOUT[low]
                if v and v.startswith("Restored/"):
                    user.append(v)
                elif v:
                    system.add(v)
            elif name.strip():
                user.append(_user_label(name.strip()))
    else:
        f = re.sub(r"^\[(gmail|google mail)\]/", "", item.folder.strip("/"), flags=re.I)
        low = f.lower()
        if low in SYSTEM:
            system.add(SYSTEM[low])
        elif low in JUNK:
            user.append(JUNK_LABEL)
        elif low in DRAFTS:
            draft = True
        elif f and low not in ARCHIVE:
            user.append(_user_label(f))
    if "read" not in item.flags and not draft:
        system.add("UNREAD")
    if "starred" in item.flags:
        system.add("STARRED")
    if "deleted" in item.flags:
        system.add("TRASH")
    return system, user, draft


def key(raw: bytes) -> str:
    mid = str(_headers(raw).get("Message-ID") or "").strip().strip("<>").strip()
    if mid:
        return "mid:" + mid
    return "sha:" + hashlib.sha256(raw.replace(b"\r\n", b"\n").rstrip(b"\n")).hexdigest()


def describe(raw: bytes) -> dict:
    h = _headers(raw)
    return {"date": _text(h.get("Date"))[:60], "subject": _text(h.get("Subject"))[:120]}


# -- writing ---------------------------------------------------------------------------------------------------------
class Restorer:
    """Restores one backup's messages, each into its person's mailbox on the account's target."""

    def __init__(self, auth, db, settings, apply: bool, skip_present: bool = True):
        from resilience import RateLimiter
        self.auth, self.db, self.settings, self.apply, self.skip_present = auth, db, settings, apply, skip_present
        self.limiter = RateLimiter(settings.per_user_qps)
        self._labels: dict[str, dict] = {}
        self._first: dict[tuple, tuple] = {}
        self.report = {"mailboxes": {}, "problems": [], "notMail": {}}
        if apply:
            with db.write() as c:
                c.execute(SCHEMA)

    def _retry(self, fn, before_retry=None):
        from resilience import retry_on_google_error
        s = self.settings
        return retry_on_google_error(max_retries=s.max_retries, base_delay=s.base_backoff, max_delay=s.max_backoff,
                                     before_retry=before_retry, label="restore")(fn)()

    def _label_ids(self, target: str, svc, names: list[str]) -> list[str]:
        """User labels by name, made parent-first ('A/B/C' needs 'A' and 'A/B')."""
        known = self._labels.get(target)
        if known is None:
            known = self._labels[target] = {l["name"]: l["id"] for l in self._retry(
                lambda: svc.users().labels().list(userId="me").execute()).get("labels", [])}
        out = []
        for name in names:
            parts = name.split("/")
            for i in range(1, len(parts) + 1):
                n = "/".join(parts[:i])
                if n not in known:
                    self.limiter.acquire()
                    known[n] = self._retry(lambda n=n: svc.users().labels().create(userId="me", body={
                        "name": n, "labelListVisibility": "labelShow", "messageListVisibility": "show"}).execute())["id"]
            out.append(known[name])
        return out

    def _present(self, svc, k: str) -> str | None:
        if not k.startswith("mid:"):
            return None
        self.limiter.acquire()
        got = self._retry(lambda: svc.users().messages().list(userId="me", q=f"rfc822msgid:{k[4:]}",
                                                              includeSpamTrash=True, maxResults=1).execute())
        return ((got.get("messages") or [{}])[0]).get("id")

    def _send(self, svc, raw: bytes, label_ids: list[str], draft: bool, k: str) -> str:
        if len(raw) <= BODY_BYTES:
            body, media = {"raw": base64.urlsafe_b64encode(raw).decode()}, None
        else:
            from googleapiclient.http import MediaIoBaseUpload
            body, media = {}, MediaIoBaseUpload(io.BytesIO(raw), mimetype="message/rfc822", resumable=True)
        self.limiter.acquire()
        if draft:
            return self._retry(lambda: svc.users().drafts().create(
                userId="me", body={"message": body}, media_body=media).execute())["message"]["id"]

        def landed():      # a transport failure after Google stored it: adopt that copy, never insert a second
            mid = self._present(svc, k)
            return {"id": mid} if mid else None
        return self._retry(lambda: svc.users().messages().insert(
            userId="me", body={**body, "labelIds": label_ids}, media_body=media,
            internalDateSource="dateHeader").execute(), before_retry=landed)["id"]

    def _note(self, target, k, target_id, folder, status, detail=""):
        if self.apply:
            with self.db.write() as c:
                c.execute("INSERT OR REPLACE INTO restore_items VALUES (?,?,?,?,?,?,?)",
                          (target, k, target_id, folder, status, detail,
                           datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))

    def _done(self, target: str, k: str) -> str | None:
        if not self.apply:
            return None
        r = self.db.conn.execute("SELECT target_id FROM restore_items WHERE target=? AND key=? AND status='RESTORED'",
                                 (target, k)).fetchone()
        return r[0] if r else None

    def put(self, item: Item, target: str) -> str:
        """One message into `target`'s mailbox; what happened to it."""
        box = self.report["mailboxes"].setdefault(target, {"folders": {}, "labels": {}})
        f = box["folders"].setdefault(item.folder or "(top)", {"backup": 0, "restored": 0, "alreadyThere": 0,
                                                              "secondCopy": 0, "tooBig": 0, "broken": 0})
        f["backup"] += 1

        def problem(what: str, why: str) -> str:
            f[what] += 1
            self.report["problems"].append({"mailbox": target, "folder": item.folder, "why": why, **describe(item.raw)})
            return what
        if not item.raw.strip() or not _headers(item.raw).keys():
            return problem("broken", "no message headers")
        if len(item.raw) > MAX_BYTES:
            return problem("tooBig", f"{len(item.raw) / 2**20:.0f} MB, over Gmail's {MAX_BYTES // 2**20} MB")
        k = key(item.raw)
        system, user, draft = placement(item)
        first = self._first.get((target, k))
        if first is None or not first[1]:          # what the backup says this message is filed under, counted once
            for name in [*(system & FOLDER_LABELS), *user]:
                box["labels"].setdefault(name, set()).add(k)
        if first is not None:
            f["secondCopy"] += 1
            if self.apply and first[0] and not first[1]:        # a draft's copy keeps the first's own place
                svc = self.auth.target_gmail(target)
                ids = sorted(system - {"UNREAD"}) + self._label_ids(target, svc, user)
                self.limiter.acquire()
                self._retry(lambda: svc.users().messages().modify(userId="me", id=first[0],
                                                                 body={"addLabelIds": ids}).execute())
            return "secondCopy"
        if not self.apply:
            self._first[(target, k)] = ("", draft)
            f["restored"] += 1
            return "restored"
        svc = self.auth.target_gmail(target)
        had = self._done(target, k) or (self._present(svc, k) if self.skip_present else None)
        if had:
            self._first[(target, k)] = (had, draft)
            for keys in box["labels"].values():       # not this restore's to count: its labels are its own
                keys.discard(k)
            f["alreadyThere"] += 1
            return "alreadyThere"
        try:
            got = self._send(svc, item.raw, sorted(system) + self._label_ids(target, svc, user), draft, k)
        except Exception as exc:      # noqa: BLE001 - Gmail refused this one: named, the rest go on
            from verification_reads import error_detail
            self._note(target, k, None, item.folder, "FAILED", error_detail(exc)[:300])
            return problem("broken", f"Gmail refused it: {error_detail(exc)[:200]}")
        self._first[(target, k)] = (got, draft)
        self._note(target, k, got, item.folder, "RESTORED")
        f["restored"] += 1
        return "restored"

    def count_check(self) -> None:
        """Each folder's label: its count on the target against how many messages this restore put under it."""
        for target, box in self.report["mailboxes"].items():
            svc = self.auth.target_gmail(target) if self.apply else None
            for name, keys in list(box["labels"].items()):
                want = len(keys)
                lid = name if name in FOLDER_LABELS else self._labels.get(target, {}).get(name)
                if not self.apply or not lid or not want:
                    box["labels"][name] = {"backup": want}
                    continue
                self.limiter.acquire()
                have = self._retry(lambda i=lid: svc.users().labels().get(userId="me", id=i).execute()).get(
                    "messagesTotal", 0)
                box["labels"][name] = {"backup": want, "target": have, "short": max(0, want - have)}


def _target_for(db, settings, mailbox: str, to: str | None) -> str:
    if to:
        return to
    mapped = db.resolve_identity(mailbox) if mailbox and mailbox != CPANEL_OWN else None
    return mapped or (f"{mailbox.split('@')[0]}@{settings.target_domain}" if mailbox else "")


def run(auth, db, settings, path: str, to: str | None, apply: bool, skip_present: bool = True,
        account_id: int | None = None) -> dict:
    """Restore every message of the backup at `path`; the report. Nothing is written without `apply`."""
    on_target = lambda a: a.rsplit("@", 1)[-1].lower() == str(settings.target_domain).lower()      # noqa: E731
    if to and not on_target(to):
        raise SystemExit(f"refused: {to} is not on this migration's target ({settings.target_domain})")
    r = Restorer(auth, db, settings, apply, skip_present)
    for item in read_backup(path, r.report["notMail"]):
        if item.mailbox == CPANEL_OWN and not to:
            r.report["notMail"][CPANEL_OWN] = r.report["notMail"].get(CPANEL_OWN, 0) + 1     # it has no address
            continue
        target = _target_for(db, settings, item.mailbox, to)
        if not target:
            raise SystemExit("a backup of one mailbox needs --to: whose mailbox it goes into")
        if not on_target(target):
            raise SystemExit(f"refused: {target} is not on this migration's target ({settings.target_domain})")
        r.put(item, target)
    r.count_check()
    r.report.update(path=os.path.basename(path), applied=apply,
                    at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    out = os.path.join(HERE, "logs", "reports", str(account_id or settings.account_id or "default"))
    os.makedirs(out, mode=0o700, exist_ok=True)
    name = os.path.join(out, f"restore-{r.report['at'].replace(':', '')}.json")
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)      # it names subjects: root-only
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(r.report, fh, indent=1, ensure_ascii=False)
    r.report["file"] = name
    return r.report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--account-id", type=int, required=True)
    ap.add_argument("--path", required=True, help="the backup: a file or a folder")
    ap.add_argument("--to", help="whose mailbox a one-mailbox backup goes into")
    ap.add_argument("--apply", action="store_true", help="write; without it, only the plan")
    ap.add_argument("--no-skip-present", action="store_true", help="insert even what the mailbox already holds")
    a = ap.parse_args(argv)
    from auth import AuthManager
    from config import Settings
    from db import MigrationDB
    st = Settings(account_id=a.account_id)
    db = MigrationDB(st.db_path)
    try:
        rep = run(AuthManager(st), db, st, a.path, a.to, a.apply, not a.no_skip_present, a.account_id)
    finally:
        db.close()
    for target, box in rep["mailboxes"].items():
        print(target)
        for folder, n in box["folders"].items():
            print(f"  {folder}: " + ", ".join(f"{k} {v}" for k, v in n.items() if v))
    print(f"{len(rep['problems'])} message(s) not restored (see {rep['file']}); not mail: {rep['notMail'] or 'none'}")
    if not a.apply:
        print("a plan only: nothing was written (--apply writes)")
    return 1 if rep["problems"] else 0


if __name__ == "__main__":
    sys.exit(main())
