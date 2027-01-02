"""
verify_sample.py -- check a migration ONE TO ONE, without taking its word for it.

The ledger records what the engine believes it did. This reads both tenants and
compares what is actually there. The ledger is used for exactly one thing, to say
WHICH source item was paired with WHICH target item; everything that is then
asserted about the pair is read fresh from each side:

  Drive     exists, same name, type, size and MD5, same modified time, same folder
            path, and the CONTENT compared byte for byte (both files downloaded and
            hashed; Google-native docs are exported to text and compared). Plus
            duplicates and strays on the target that the ledger would never mention.
  Gmail     the raw message, byte for byte -- or, where a Drive link was rewritten,
            against the same rewrite recomputed here; where Google added headers,
            said so instead of hiding it. Labels, unread state, dates, and duplicate
            Message-IDs.
  Calendar  the fields a person sees: title, time, place, attendees, recurrence...
  Contacts  names, addresses, numbers, organisations...
  Tasks     title, notes, status, due date, and the list each sits in.

Comparisons only read the tenants. The optional --repair-after-user mode repairs
supported target differences and rechecks that user; the source stays read-only.
A check that could not be made says so and makes the verdict INCOMPLETE; it is never counted as a pass. That is the same rule
the run report follows, and for the same reason.

Run standalone (`python verify_sample.py --account-id 3`), or automatically at the
end of `main.py migrate --verify-after`, which is how a quick migration checks
itself on the server with nobody watching.
"""
from __future__ import annotations

import base64
import copy
import email
import functools
import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
import unicodedata
from contextlib import contextmanager
from collections.abc import Iterator
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from email.parser import BytesHeaderParser
from googleapiclient.http import MediaIoBaseDownload
import user_signin
from account_in_use import GUEST_SINCE, Seen, remember, set_apart
from config import HANDED_OVER, WITH_A_COLLEAGUE
from contacts_engine import ALSO, PERSON_FIELDS, STARRED, _contact_write_body, _groups_of, _photo, _source, _update_time
from domain_guard import since_switch
from db import DRIVE_ITEM_TYPES, not_there
from drive_engine import handed_to, shares_since
from link_rewrite import opens_old
from pagination import as_called_now
from people_left import ended_there
from tasks_engine import orders
from verification_reads import error_detail, off_there, status_of

# The CLI and repair callbacks must share the same module and cancellation type.
if __name__ == "__main__":
    sys.modules.setdefault("verify_sample", sys.modules[__name__])


class VerificationCancelled(BaseException):
    """Cooperative stop must escape per-item error collectors."""


class _HashSink:
    """File-like sink for chunked Drive downloads; retain only fixed-size digests."""
    def __init__(self):
        self.size = 0
        self.md5 = hashlib.md5()
        self.sha256 = hashlib.sha256()

    def write(self, chunk):
        self.size += len(chunk)
        self.md5.update(chunk)
        self.sha256.update(chunk)
        return len(chunk)

    def result(self):
        return {"size": self.size, "md5": self.md5.hexdigest(), "sha256": self.sha256.hexdigest()}


def _stop_check():
    from resilience import shutdown_requested
    if shutdown_requested():
        raise VerificationCancelled("verification stopped by operator")


HERE = os.path.dirname(os.path.abspath(__file__))
FOLDER = "application/vnd.google-apps.folder"
DRIVE_METADATA_BATCH_SIZE = 25

# Metadata can run in parallel, but each content read may materialise a large
# native document plus canonical copies and embedded images. Share this slot
# across ALL user workers, including the separate native-link read path.
def _content_slots() -> int:
    """VERIFY_CONTENT_SLOTS pins it; otherwise one per 2 GB available (a large comparison peaked
    near 2 GB, info@ 14 Nov), 1 to 4. One slot for the whole box made P3.7 run 8's verify serial:
    c01's Drive took 64 minutes with the CPU idle, 41 users would have taken most of a day."""
    if os.getenv("VERIFY_CONTENT_SLOTS"):
        return max(1, int(os.environ["VERIFY_CONTENT_SLOTS"]))
    try:
        import resources
        return max(1, min(4, int(resources.probe().ram_usable_gb // 2)))
    except Exception:      # noqa: BLE001 - unknown memory: the old safe value
        return 1


_CONTENT_SLOT = threading.BoundedSemaphore(_content_slots())


def _glibc():
    try:
        import ctypes
        return ctypes.CDLL("libc.so.6")
    except OSError:      # not Linux/glibc (the dev Mac): nothing to tune
        return None


_LIBC = _glibc()
M_ARENA_MAX = -8


def limit_arenas(n: int = 2) -> None:
    """glibc gives each thread its own memory pool and keeps every pool's high-water mark. A verify runs
    dozens of threads (users x file workers), so one large comparison per thread left gigabytes held:
    info@'s Drive alone held 2.1 GB after its walk (probe, 14 Nov 2026), and four users reached 11 GB
    (10 Nov). main.py caps its shard processes the same way (MALLOC_ARENA_MAX=2)."""
    if _LIBC is not None and not os.getenv("MALLOC_ARENA_MAX"):
        _LIBC.mallopt(M_ARENA_MAX, n)


def give_back_memory() -> None:
    """Return freed memory to the system after a large comparison instead of keeping it as a high-water mark."""
    if _LIBC is not None:
        _LIBC.malloc_trim(0)


@contextmanager
def _content_slot():
    while not _CONTENT_SLOT.acquire(timeout=0.25):
        _stop_check()
    try:
        _stop_check()
        yield
    finally:
        _CONTENT_SLOT.release()
        give_back_memory()      # every content read can materialise a large document


def _drive_file_workers() -> int:
    """How many of one user's Drive files are compared at once (VERIFY_DRIVE_WORKERS, 1-16; default 6).
    Bounded by the metadata window (25) and paced by the same per-user and per-project limiters."""
    try:
        return max(1, min(16, int(os.getenv("VERIFY_DRIVE_WORKERS", "6"))))
    except ValueError:
        return 6
DRIVE_META_FIELDS = ("id,name,mimeType,parents,size,md5Checksum,createdTime,modifiedTime,trashed,ownedByMe,owners(emailAddress),version,"
                     "inheritedPermissionsDisabled,starred,description,folderColorRgb,copyRequiresWriterPermission,"
                     "downloadRestrictions(itemDownloadRestriction),writersCanShare,contentRestrictions(readOnly,reason),driveId,"
                     "permissions(id,type,role,emailAddress,domain,deleted,expirationTime,view)")
# Files larger than this are compared by size and MD5 only. Both sides are read into
# memory to hash, and a sample is small; a 2 GB video is not what it is for.
MAX_COMPARE_BYTES = 25 * 1024 * 1024
# What a receipted message is still read for: the headers the check uses, with the labels, read
# state and date Gmail returns with any metadata read (see Verifier._receipts).
RECEIPT_HEADERS = ("Message-ID", "Date")
NATIVE_EXPORT = {
    "application/vnd.google-apps.document": "text/plain",
    "application/vnd.google-apps.spreadsheet": "text/csv",
    "application/vnd.google-apps.presentation": "text/plain",
}
SCRIPT_MIME = "application/vnd.google-apps.script"
SCRIPT_EXPORT = "application/vnd.google-apps.script+json"


def script_files(exported: bytes) -> list[tuple]:
    """An Apps Script project as what a person wrote: (name, type, code) per file, ids left out."""
    return sorted((f.get("name"), f.get("type"), f.get("source"))
                  for f in json.loads(exported or b"{}").get("files", []))


# Headers Google is known to add when it stores a message. Their presence on the
# target and not the source is reported as "equivalent", never as a difference and
# never silently.
VOLATILE_HEADERS = {"received", "x-received", "x-gm-message-state", "x-google-smtp-source",
                    "return-path", "delivered-to", "authentication-results", "received-spf",
                    "x-forwarded-encrypted",  # stamped by Gmail on storage in the target mailbox, never by the source
                    "arc-seal", "arc-message-signature", "arc-authentication-results"}
PEOPLE_BATCH_SIZE = 200  # People API getBatchGet limit; halves calls for every 200 contacts per tenant.
GMAIL_BATCH_SIZE = 10  # Bound response memory while collapsing per-message HTTP round trips.
VERIFY_PROGRESS_EVERY = 500  # Keep large-mailbox job logs useful without one line per message.
log = logging.getLogger(__name__)

ALL_SERVICES = ("drive", "gmail", "calendar", "contacts", "tasks", "chat", "directory")


def _gmail_batch_size():
    """Stay within Gmail's recommended maximum; ten remains the memory-safe default."""
    try:
        return max(1, min(50, int(os.getenv("VERIFY_GMAIL_BATCH_SIZE", str(GMAIL_BATCH_SIZE)))))
    except ValueError:
        return GMAIL_BATCH_SIZE


def _gmail_meta_batch_size():
    """Label-and-header reads per batch (VERIFY_GMAIL_META_BATCH, 1-50; default 10). 50 was tried (a. -> b., 9 Dec 2026):
    Gmail answered 429 to inner reads of nearly every 50-read batch -- it limits how many requests one mailbox has in
    flight, not only how many a second -- and the budget fell to 80 units/s with 60 s cooldowns, slower than 10. Raise it
    only after measuring a mailbox at the new size with no 429."""
    try:
        return max(1, min(50, int(os.getenv("VERIFY_GMAIL_META_BATCH", "10"))))
    except ValueError:
        return 10


def _gmail_read_window():
    """How many batch pairs are read ahead (VERIFY_GMAIL_WINDOW, 1-8; default 8). 4 ran a mailbox at about a
    tenth of Gmail's per-user quota (dharan, 2026-10-23); 8 stays near a fifth. info@'s check was 631 min."""
    try:
        return max(1, min(8, int(os.getenv("VERIFY_GMAIL_WINDOW", "8"))))
    except ValueError:
        return 4


def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# ---------------------------------------------------------------------------
# Comparisons. Pure: dicts and bytes in, a list of differences out (empty = the
# same). Kept apart from the fetching so each rule can be tested on its own.
# ---------------------------------------------------------------------------
def compare_drive_file(src: dict, tgt: dict, src_path: str, tgt_path: str) -> list[str]:
    """Metadata of one migrated Drive item. `src`/`tgt` carry name, mimeType, size,
    md5Checksum, modifiedTime and the settings a person sees (drive_engine.lost_settings)."""
    from drive_engine import setting_diffs
    out = []
    for key, label in (("name", "name"), ("mimeType", "type")):
        if src.get(key) != tgt.get(key):
            out.append(f"{label} differs: {src.get(key)!r} -> {tgt.get(key)!r}")
    if src.get("mimeType") != FOLDER:
        if src.get("md5Checksum") != tgt.get("md5Checksum"):
            out.append(f"MD5 differs: {src.get('md5Checksum')} -> {tgt.get('md5Checksum')}")
        if str(src.get("size")) != str(tgt.get("size")) and src.get("md5Checksum"):
            out.append(f"size differs: {src.get('size')} -> {tgt.get('size')}")
    if (src.get("modifiedTime") or "")[:19] != (tgt.get("modifiedTime") or "")[:19]:
        out.append(f"modified time not preserved: {src.get('modifiedTime')} -> {tgt.get('modifiedTime')}")
    if src_path != tgt_path:
        out.append(f"folder path differs: {src_path!r} -> {tgt_path!r}")
    return out + setting_diffs(src, tgt)


def normalise_message(raw: bytes, *, ignored_root_headers=(), root_keep=None) -> tuple[dict, bytes]:
    """(normalised root headers, canonical MIME tree) for non-byte-identical mail.

    Flattening leaf bytes alone loses attachment filenames, content types and
    multipart nesting: a message could be called equivalent after an attachment
    was renamed or changed from text to binary. Keep each part's semantic headers
    and tree position while ignoring transfer encoding and generated boundaries.
    """
    msg = email.message_from_bytes(raw)

    ignored_root = {name.lower() for name in ignored_root_headers}

    def part_headers(part, omit=()):
        omit = set(omit)
        headers: dict[str, list[str]] = {}
        for name, value in part.items():
            key = name.lower()
            # Content-Type is taken from the part itself below, so an absent header (text/plain) equals the
            # default one a mail system adds; MIME-Version carries no content (28 Nov: a plain draft and its Gmail
            # copy with only those added read 'different', and draft recovery never mapped a copy).
            if (key in VOLATILE_HEADERS or key in omit or key in ("content-transfer-encoding", "mime-version",
                                                                  "content-type")):
                continue
            if key == "content-disposition":
                params = part.get_params(header="content-disposition", unquote=True) or []
                semantic = sorted((str(k).lower(), " ".join(str(v or "").split()))
                                  for k, v in params[1:])
                disposition = str(params[0][0]).lower() if params else ""
                normalized = json.dumps([disposition, semantic], ensure_ascii=True,
                                        separators=(",", ":"))
            else:
                normalized = " ".join(str(value).split())
            headers.setdefault(key, []).append(normalized)
        params = part.get_params(header="content-type", unquote=True) or []
        # A text part's charset only says how its bytes were encoded; the decoded text is what is compared.
        dropped = {"boundary"} | ({"charset"} if part.get_content_maintype() == "text" else set())
        semantic = sorted((str(k).lower(), " ".join(str(v or "").split()))
                          for k, v in params[1:] if str(k).lower() not in dropped)
        headers["content-type"] = [json.dumps([part.get_content_type().lower(), semantic],
                                              ensure_ascii=True, separators=(",", ":"))]
        return headers

    def mime_tree(part, root=False):
        payload = part.get_payload()
        if part.is_multipart() and isinstance(payload, list):
            body = [mime_tree(child) for child in payload]
        else:
            data = part.get_payload(decode=True)
            if data is None:
                data = payload if isinstance(payload, bytes) else str(payload or "").encode(
                    part.get_content_charset() or "utf-8", errors="replace")
            if part.get_content_maintype() == "text":
                # Line endings in text are not content: link rewriting may turn CRLF into LF.
                data = data.replace(b"\r\n", b"\n")
            body = base64.b64encode(data).decode("ascii")
        headers = part_headers(part, ignored_root if root else ())
        if root and root_keep is not None:
            # A caller that compares the addressed headers itself (compare_draft) keeps only the root's structure:
            # Bitport's own recovery marker on a draft copy is not a difference (28 Nov 2026).
            headers = {k: v for k, v in headers.items() if k in root_keep}
        return [headers, body]

    headers = part_headers(msg)
    body = json.dumps(mime_tree(msg, root=True), ensure_ascii=True,
                      separators=(",", ":")).encode("ascii")
    return headers, body


def compare_message(src_raw: bytes, tgt_raw: bytes, expected_after_rewrite: bytes | None = None) -> tuple[str, list[str]]:
    """('identical' | 'identical after rewrite' | 'equivalent' | 'different', notes)."""
    if src_raw == tgt_raw:
        return "identical", []
    if expected_after_rewrite is not None and expected_after_rewrite == tgt_raw:
        return "identical after rewrite", ["Drive links repointed at the copies on the target, as intended"]
    want = expected_after_rewrite if expected_after_rewrite is not None else src_raw
    sh, sb = normalise_message(want)
    th, tb = normalise_message(tgt_raw)
    assigned_id = "message-id" not in sh and "message-id" in th
    if assigned_id:
        th.pop("message-id")
    if sh == th and sb == tb:
        if assigned_id:
            return "equivalent", ["Gmail assigned a Message-ID absent from the source; other compared headers and payload match"]
        source_headers, target_headers = BytesHeaderParser().parsebytes(want), BytesHeaderParser().parsebytes(tgt_raw)
        names = {k.lower(): k for h in (source_headers, target_headers) for k in h.keys()}
        ignored = [names[k] for k in sorted(names) if k in VOLATILE_HEADERS
                   and source_headers.get_all(k) != target_headers.get_all(k)]
        return "equivalent", ["same message; ignored storage-header differences: " +
                              (", ".join(ignored) or "none; equivalent decoded payload and normalised headers")]
    notes = []
    for k in sorted(set(sh) | set(th)):
        if sh.get(k) != th.get(k):
            notes.append(f"header {k}: {sh.get(k)} -> {th.get(k)}")
    if sb != tb:
        notes.append(f"body differs ({len(sb)} -> {len(tb)} bytes)")
    return "different", notes


def _gone_from_source(exc, res: dict) -> bool:
    """A 404 reading the SOURCE: deleted there after it was copied. Nothing is left to
    compare, so it is neither a check made nor one that could not be -- it is counted and
    said (two contacts turned a user INCOMPLETE, 2026-10-10)."""
    if not _is_not_found(exc):
        return False
    _gone(res)
    return True


def _gone(res: dict) -> None:
    res["checked"] -= 1
    res["goneFromSource"] = res.get("goneFromSource", 0) + 1


def _is_not_found(exc) -> bool:
    """Recognise a real 404 both before and after resilience wraps Google errors.

    `retry_on_google_error` turns permanent HttpErrors into PermanentAPIError, so looking
    only at `exc.resp.status` misses those 404s. Quota, transport, and permission failures
    must remain INCOMPLETE; they are not proof that an item is missing.
    """
    status = getattr(getattr(exc, "resp", None), "status", None)
    if status == 404:
        return True
    text = str(exc)
    match = re.search(r"\bHTTP\s+(\d{3})\b", text, re.IGNORECASE)
    if match and int(match.group(1)) == 404:
        return True
    return bool(re.search(r"\bnotFound\b", text, re.IGNORECASE))


def compare_grants(src_perms: list[dict], tgt_perms: list[dict], translate, src_domain: str, tgt_domain: str,
                   skipped_ids: set[str], source_id: str, owed_ids: set[str] = frozenset()) -> dict:
    """Who can see one file, source against target.

    Each grant is reduced to (who, role) -- the thing a person would notice
    changing -- with the source's people translated to their target addresses.
      matched         on both
      notReproduced   on the source, not the target, AND the migration recorded that it
                      deliberately did not create it (the grantee has no account on the
                      target). Said, never hidden -- but not a fault.
      missing         on the source, not the target, and nothing explains it
      extra           on the target and NOT on the source: access nobody granted
    A person without an account there has none for any item: "*:<who>" among the ids. The record is that of the folder they
    were let into alone, and until lesson 297 whatever lies in such a folder was named.
    """
    from acl_audit import _grant_key
    want = {k for k in (_grant_key(p, translate, src_domain, tgt_domain) for p in src_perms if not p.get("deleted")) if k}
    got = {k for k in (_grant_key(p, lambda e: e) for p in tgt_perms if not p.get("deleted")) if k}

    def decided(k, ids):
        kind, who, _role = k
        whom = who if kind in ("user", "group") else f"domain:{who}" if kind == "domain" else "anyone"
        return f"{source_id}:{whom}" in ids or f"*:{whom}" in ids
    missing = sorted(want - got)
    explained = [k for k in missing if decided(k, skipped_ids)]
    # Owed (the colleague has no target account YET) is still due; any other skip is a decision
    # that stands (an outsider with no Google account) and leaves nothing to check.
    return {"matched": len(want & got), "notReproduced": [list(k) for k in explained],
            "owed": sum(1 for k in explained if decided(k, owed_ids)),
            "missing": [list(k) for k in missing if k not in explained], "extra": [list(k) for k in sorted(got - want)]}


def compare_draft(src_raw: bytes, tgt_raw: bytes, translate) -> tuple[str, list[str]]:
    """('equivalent' | 'different', differences). Gmail rebuilds a draft's Message-Id, Date and From
    when it is created, so no copy of a draft is byte-identical to its source. What a person wrote
    is who it is addressed to, its subject and its body (attachments included) -- those are compared,
    and From only after the migration's own address mapping."""
    from email.policy import default
    from email.utils import parseaddr
    # policy.default reads a raw UTF-8 header and an RFC 2047 encoded one to the same text.
    s = email.message_from_bytes(src_raw, policy=default)
    t = email.message_from_bytes(tgt_raw, policy=default)

    def hdr(m, k):
        return " ".join(str(m.get(k, "")).split())
    diffs = [f"{k}: {hdr(s, k)!r} -> {hdr(t, k)!r}"
             for k in ("to", "cc", "bcc", "subject", "reply-to", "in-reply-to", "references") if hdr(s, k) != hdr(t, k)]
    sa, ta = parseaddr(str(s.get("from", "")))[1].lower(), parseaddr(str(t.get("from", "")))[1].lower()
    if translate(sa) != ta:
        diffs.append(f"from: {sa} -> {ta}")
    regenerated = ("message-id", "date", "from", "to", "cc", "bcc", "subject",
                   "reply-to", "in-reply-to", "references")
    structure = {"content-type", "content-disposition"}
    if (normalise_message(src_raw, ignored_root_headers=regenerated, root_keep=structure)[1]
            != normalise_message(tgt_raw, ignored_root_headers=regenerated, root_keep=structure)[1]):
        diffs.append("body or attachments differ")
    return ("different" if diffs else "equivalent"), diffs


# Gmail's coloured "superstars": no API can apply them. Not a difference this tool could close.
from gmail_engine import SUPERSTARS  # noqa: E402


CATEGORIES = {"CATEGORY_PERSONAL", "CATEGORY_SOCIAL", "CATEGORY_PROMOTIONS", "CATEGORY_UPDATES", "CATEGORY_FORUMS"}


def _primary_is_no_category(names: set[str]) -> set[str]:
    """CATEGORY_PERSONAL is Gmail's Primary tab, and Primary is also where a message with no category label
    shows -- so CATEGORY_PERSONAL alone and no category at all look the same to the user. Gmail adds it to
    inserted and DMS-delivered mail on its own and puts it back when removed (account 3, 14 Nov 2026: 2,857
    messages). Operator's rule, 14 Nov: a label difference the user cannot see is not a difference. Any OTHER
    category still counts: Updates or Promotions put a message in a different tab."""
    if names & CATEGORIES == {"CATEGORY_PERSONAL"}:
        return names - {"CATEGORY_PERSONAL"}
    return names


def compare_labels(src_names: set[str], tgt_names: set[str]) -> list[str]:
    src_names = _primary_is_no_category(set(src_names) - SUPERSTARS)
    tgt_names = _primary_is_no_category(set(tgt_names) - SUPERSTARS)
    # Gmail label names are Unicode text. Compare canonical forms and
    # normalized whitespace so visually equivalent names (notably labels
    # containing decomposed Nepali text) do not become false deltas.
    def key(value: str) -> str:
        return " ".join(unicodedata.normalize("NFC", str(value)).split())

    src = {key(name): name for name in src_names}
    tgt = {key(name): name for name in tgt_names}
    out = []
    if src.keys() - tgt.keys():
        out.append(f"labels missing on the target: {sorted(src[k] for k in src.keys() - tgt.keys())}")
    if tgt.keys() - src.keys():
        out.append(f"labels added on the target: {sorted(tgt[k] for k in tgt.keys() - src.keys())}")
    return out


def _norm_when(t: dict | None) -> str:
    """The moment, in UTC: Calendar answers 14:00+05:45 on one side and 08:15Z on the other
    for the same event, and those are equal."""
    if not t:
        return ""
    if t.get("dateTime"):
        try:
            return datetime.fromisoformat(t["dateTime"].replace("Z", "+00:00")) \
                .astimezone(timezone.utc).isoformat()
        except ValueError:
            return t["dateTime"]
    return t.get("date") or ""


def compare_event(src: dict, tgt: dict, translate, lookup=None, notes: list | None = None, links: bool = True) -> list[str]:
    """`lookup` maps a source Drive id to its target id. The engine repoints Drive links in an
    event's description and location, so those two fields are equal when the source text put
    through the engine's OWN rewriter is exactly the target's -- said in `notes`, not hidden.
    `links` False: this migration leaves links as they are (REWRITE_DRIVE_LINKS)."""
    if src.get("status") == "cancelled":      # of one Google promises little more than its name
        return [] if tgt.get("status") == "cancelled" else [f"status: 'cancelled' -> {tgt.get('status')!r}"]
    out = []
    usual = {"transparency": "opaque", "visibility": "default"}      # Google leaves these out, or says them once they were set
    for f in ("summary", "description", "location", "status", "transparency", "visibility", "colorId"):
        a, b = (None if x.get(f) in ("", usual.get(f)) else x.get(f) for x in (src, tgt))
        if lookup and f in ("description", "location") and b:
            from link_rewrite import OLD_LINK, rewrite_text
            linked = rewrite_text(b, lookup)[0]
            if links and linked != b:      # its file came after it: named on its own, whatever else differs (lesson 319)
                out.append(f"{f}: {OLD_LINK}")
                b = linked
            if a and a != b and rewrite_text(a, lookup)[0] == b:
                if notes is not None:
                    notes.append(f"{f}: Drive links repointed at the copies on the target, as intended")
                continue
        if a != b:
            out.append(f"{f}: {a!r} -> {b!r}")
    for f in ("start", "end"):
        a, b = _norm_when(src.get(f)), _norm_when(tgt.get(f))
        if a != b:
            out.append(f"{f}: {a} -> {b}")
    if (src.get("recurrence") or []) != (tgt.get("recurrence") or []):
        out.append(f"recurrence: {src.get('recurrence')} -> {tgt.get('recurrence')}")
    a = sorted({translate((x.get("email") or "").lower()) for x in src.get("attendees") or []})
    # The calendar an event lives in is added as its attendee when that is not the
    # primary -- Google's import rule, not a guest -- and Google marks it `self`. Ignored
    # only when the source never had it.
    b = sorted({e for x in tgt.get("attendees") or [] for e in [since_switch((x.get("email") or "").lower(), "target")]
                if e in a or not x.get("self")})
    if a != b:
        out.append(f"attendees: {a} -> {b}" + (f" ({GUEST_SINCE})" if a == sorted({translate(e) for e in b}) else ""))
    if lookup:
        # Each attached file that has a copy must be attached as that copy; one with none is left out on purpose.
        there = {x.get("fileId") for x in tgt.get("attachments") or []}
        lost = [x for x in src.get("attachments") or [] if x.get("fileId") and lookup(x["fileId"])
                and not {lookup(x["fileId"]), x["fileId"]} & there]
        if lost:
            out.append(f"attachments missing on the target: {len(lost)}")
    if notes is not None:
        # Carried, but how Google hands them back has not been read on a real pair of Workspaces: said, never counted as a
        # difference (lesson 265).
        ring = lambda e: [bool((e.get("reminders") or {}).get("useDefault")),      # noqa: E731
                          sorted((o.get("method"), o.get("minutes")) for o in (e.get("reminders") or {}).get("overrides") or [])]
        may = lambda e: [e.get("guestsCanModify", False), e.get("guestsCanInviteOthers", True), e.get("guestsCanSeeOtherGuests", True)]      # noqa: E731
        said = {since_switch((x.get("email") or "").lower(), "target"): x.get("responseStatus") for x in tgt.get("attendees") or []}
        lost = [x for x in src.get("attendees") or [] if x.get("responseStatus") not in (None, "needsAction")
                and said.get(translate((x.get("email") or "").lower()), x["responseStatus"]) != x["responseStatus"]]
        notes += [f"{what}: not as in the old calendar" for what, off in (
            ("reminders", ring(src) != ring(tgt)), ("what guests may do", may(src) != may(tgt)), ("a guest's answer", lost)) if off]
    return out


def _birthdays(person: dict) -> list:
    return sorted(tuple((b.get("date") or {}).get(k) or 0 for k in ("year", "month", "day"))
                  for b in person.get("birthdays") or [] if b.get("date"))


def _vals(person: dict, key: str, sub: str) -> list[str]:
    return sorted({str((v.get(sub) or "")).strip() for v in person.get(key) or [] if v.get(sub)})


def compare_contact(src: dict, tgt: dict, translate) -> list[str]:
    out = []
    def digits(values): return sorted({re.sub(r"\D", "", v) for v in values})

    def preferred_name(person):
        names = person.get("names") or []
        if not names:
            return {}
        def priority(pair):
            index, name = pair
            metadata = name.get("metadata") or {}
            source = metadata.get("source") or {}
            return bool(metadata.get("primary")), source.get("type") == "CONTACT", -index
        return max(enumerate(names), key=priority)[1]

    def name_aliases(person):
        aliases = set()
        for name in person.get("names") or []:
            text = (name.get("displayName") or "").strip()
            if not text:
                text = " ".join(str(name.get(k) or "").strip() for k in
                                ("honorificPrefix", "givenName", "middleName", "familyName", "honorificSuffix")
                                if str(name.get(k) or "").strip())
            if text:
                aliases.add(" ".join(unicodedata.normalize("NFKC", text).split()).casefold())
        for nickname in person.get("nicknames") or []:
            text = (nickname.get("value") or "").strip()
            if text:
                aliases.add(" ".join(unicodedata.normalize("NFKC", text).split()).casefold())
        return aliases

    src_name, tgt_name = preferred_name(src), preferred_name(tgt)
    written = _contact_write_body(src)[0], _contact_write_body(tgt)[0]      # of two birthdays or notes Google takes one
    for label, a, b in (
        ("given name", [src_name.get("givenName")] if src_name.get("givenName") else [],
         [tgt_name.get("givenName")] if tgt_name.get("givenName") else []),
        ("family name", [src_name.get("familyName")] if src_name.get("familyName") else [],
         [tgt_name.get("familyName")] if tgt_name.get("familyName") else []),
        ("emails", sorted({translate(v.lower()) for v in _vals(src, "emailAddresses", "value")}),
                   sorted({v.lower() for v in _vals(tgt, "emailAddresses", "value")})),
        ("phones", digits(_vals(src, "phoneNumbers", "value")), digits(_vals(tgt, "phoneNumbers", "value"))),
        ("organisations", _vals(src, "organizations", "name"), _vals(tgt, "organizations", "name")),
        ("job titles", _vals(src, "organizations", "title"), _vals(tgt, "organizations", "title")),
        ("birthdays", *map(_birthdays, written)),
        ("addresses", _vals(src, "addresses", "formattedValue"), _vals(tgt, "addresses", "formattedValue")),
        ("notes", *(_vals(body, "biographies", "value") for body in written)),
        ("urls", _vals(src, "urls", "value"), _vals(tgt, "urls", "value")),
    ):
        if a != b:
            out.append(f"{label}: {a} -> {b}")
    if name_aliases(src) != name_aliases(tgt):
        out.append(f"names and nicknames: {sorted(name_aliases(src))} -> {sorted(name_aliases(tgt))}")
    for field in ("occupations", "relations", "userDefined", *ALSO):
        a, b = (sorted(json.dumps({k: v for k, v in value.items() if not k.startswith("formatted")}, sort_keys=True)
                       for value in body.get(field) or []) for body in written)
        if a != b:
            out.append(f"{field}: {a} -> {b}")
    # A photo never reads back as it was sent: whether there is one is all that can be compared.
    if _photo(src) and not _photo(tgt):
        out.append("photo missing on the target")
    elif not _photo(src) and _photo({"photos": [p for p in tgt.get("photos") or [] if _source(p) == "CONTACT"]}):
        out.append("photo: none -> one")
    return out


def compare_task(src: dict, tgt: dict, db=None) -> list[str]:
    """`db`: Drive links in its title and notes have to open the copies."""
    if db is not None:
        from link_rewrite import rewrite_fields
        src = rewrite_fields(src, ("title", "notes"), copy_lookup(db, json.dumps(tgt).encode()))
    out = []
    for f in ("title", "notes", "status", "completed"):
        a, b = src.get(f) or None, tgt.get(f) or None
        if a != b:
            out.append(f"{f}: {a!r} -> {b!r}")
    if (src.get("due") or "")[:10] != (tgt.get("due") or "")[:10]:
        out.append(f"due: {src.get('due')} -> {tgt.get('due')}")
    return out


# ---------------------------------------------------------------------------
# Reading the tenants
# ---------------------------------------------------------------------------
def _sample(items: list, limit: int | None) -> list:
    """`limit` items spread evenly over the list (all of it when there are fewer), in a fixed
    order so the same ledger is sampled the same way twice -- and a difference found once is
    found again, not lost to a different draw."""
    if not limit or len(items) <= limit:
        return items
    ordered = sorted(items, key=lambda x: str(x[0]))
    return [ordered[int(i * len(ordered) / limit)] for i in range(limit)]


# -- reusing a Drive content comparison ----------------------------------------
# Opening both copies (download, export, Docs/Sheets/Slides structure, image hashes) is
# the slow part of a Drive check: hours for a big user, and all of it again after any
# interruption. Drive's `version` rises on every change to a file, so a comparison made
# when the source and the target were at these exact versions, by this exact comparison
# code, cannot have a different answer now. Reused only then; a failed read is never kept.
_CODE_DIGEST = None


def _comparison_code() -> str:
    global _CODE_DIGEST
    if _CODE_DIGEST is None:
        import hashlib as _h
        from pathlib import Path
        here = Path(__file__).resolve().parent
        _CODE_DIGEST = _h.sha256(b"".join(
            (here / f).read_bytes() for f in ("verify_sample.py", "native_fidelity.py", "native_repair.py",
                                              "verification_reads.py", "link_rewrite.py")
            if (here / f).exists())).hexdigest()[:24]
    return _CODE_DIGEST


def _cache_table(db) -> None:
    with db.write() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS drive_content_cache (
            source_user TEXT NOT NULL, source_id TEXT NOT NULL, target_id TEXT NOT NULL,
            source_version TEXT NOT NULL, target_version TEXT NOT NULL, code TEXT NOT NULL,
            diffs TEXT NOT NULL, compared_at TEXT NOT NULL,
            PRIMARY KEY (source_user, source_id, target_id))""")


def drive_content_cache_get(db, user, sid, tid, sm, tm):
    sv, tv = sm.get("version"), tm.get("version")
    if not sv or not tv or not hasattr(db, "write"):
        return None
    try:
        row = db.conn.execute("SELECT source_version, target_version, code, diffs, compared_at FROM "
                              "drive_content_cache WHERE source_user=? AND source_id=? AND target_id=?",
                              (user, sid, tid)).fetchone()
    except Exception:      # noqa: BLE001 - no table yet: nothing to reuse
        return None
    if not row or (row[0], row[1], row[2]) != (str(sv), str(tv), _comparison_code()):
        return None
    kept = json.loads(row[3])
    if isinstance(kept, list):                 # never written this way; read as "not reusable"
        return None
    return {"diffs": kept["diffs"], "ev": kept.get("ev", {}), "at": row[4]}


# What a comparison established about the file besides its differences -- the coverage
# rules read these (verification_coverage: native features checked / matched), so a
# reused result carries them or it would read as "not checked".
CACHED_EVIDENCE = ("opened", "how", "bytes", "sha256", "nativeFeaturesChecked", "nativeFeaturesMatched")


def drive_content_cache_put(db, user, sid, tid, sm, tm, diffs, ev=None) -> None:
    sv, tv = sm.get("version"), tm.get("version")
    if not sv or not tv or not hasattr(db, "write"):
        return
    try:
        _cache_table(db)
        with db.write() as c:
            c.execute("INSERT OR REPLACE INTO drive_content_cache VALUES (?,?,?,?,?,?,?,?)",
                      (user, sid, tid, str(sv), str(tv), _comparison_code(),
                       json.dumps({"diffs": diffs, "ev": {k: (ev or {})[k] for k in CACHED_EVIDENCE if k in (ev or {})}}),
                       datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
    except Exception as exc:      # noqa: BLE001 - a cache that cannot be written only costs time
        log.warning("drive comparison cache not written for %s: %s", sid, exc)


def mail_text(raw: bytes) -> bytes:
    """An email with each of its parts decoded behind it: a base64 or quoted-printable body hides the ids in it."""
    return b"\n".join([raw, *(p.get_payload(decode=True) or b"" for p in email.message_from_bytes(raw).walk()
                              if not p.is_multipart())])


def copy_lookup(db, target_bytes: bytes):
    """The rewriter's lookup, for checking one target item: a source id resolves to
    the copy this item actually names when that is one of its genuine copies (one
    file shared with many users has one copy per user), otherwise to the default
    pick. A link to anything that is not a copy of that source file still differs."""
    many = getattr(db, "targets_for_source_id", None)

    def lookup(source_id: str):
        if many:
            for tid in many(source_id):
                if tid.encode() in target_bytes:
                    return tid
        return db.target_for_source_id(source_id)
    return lookup


def _google_own(sender: str) -> str | None:
    """The subject Google's own mail from exactly this sender starts with ("" for any subject), or None when the
    sender is not one of Google's own (tally.GOOGLE_OWN_MAIL). Nothing looser: a google.com domain is not enough."""
    import email.utils
    import tally
    address = email.utils.parseaddr(sender or "")[1].lower()
    return next((subject for own, subject in tally.GOOGLE_OWN_MAIL if own == address), None)


def _google_welcome(sender: str) -> bool:
    """Exactly Google's account-welcome sender, nothing looser (a google.com domain is not enough)."""
    return _google_own(sender) == ""


class Verifier:
    @property
    def mail_user(self) -> str:
        """The account this person's MAIL is checked in (User map), else their one target."""
        return getattr(self, "_mail_user", None) or self.tgt_user

    def __init__(self, auth, db, settings, source_user: str, target_user: str, retry=lambda f: f,
                 limit: int | None = None, on_api_attempt=None, on_progress=None):
        self.auth, self.db, self.settings = auth, db, settings
        # An old account that is gone is named on nothing there any more: that only the copy names them is no difference.
        self.old_account_gone = functools.cache(lambda who: ended_there(auth, db, settings, who) is False)
        self._native_mine: dict = {}      # this user's own per-minute Docs/Sheets/Slides buckets
        # Set only while one unverified file is being compared again (_retry_unverified): past it,
        # no further attempt starts for that file. Live, one Google Doc held the retry pass for 15+
        # minutes at 0/1 (info@, 4 Nov 2026), retrying a read that timed out every time.
        self._file_deadline: float | None = None
        self._native_lock = threading.Lock()
        self._gmail_budgets = {}
        self.src_user, self.tgt_user = source_user, target_user
        # A person split on the User map: their mail is checked in their mail account.
        from db import mail_account
        self._mail_user = mail_account(db, source_user, target_user)
        self._retry = retry
        self.evidence: list[dict] = []
        # None checks every item the ledger pairs (a sample migration, a small user); a number
        # checks that many of each kind, evenly spread -- see verify_user.
        self.limit = limit
        self._picked: dict[str, tuple[int, int]] = {}
        self._on_api_attempt = on_api_attempt
        self._on_progress = on_progress
        self._operation = "initialising verifier"
        import verify_resilience as vr
        self._vr = vr
        self._unverified = vr.UnverifiedStore(db)
        self._retry_ctx: dict[str, dict] = {}       # transient-unverified files awaiting the retry pass
        self._drives: dict = {}      # old shared drive: this check, for what lies in it (_inside)
        self._known_unverified: set[str] = set()
        self._stats = {"identical": 0, "different": 0, "unverified": 0, "verified": 0, "phase": "idle",
                       "currentDocument": None, "currentMime": None, "currentSince": None,
                       "lastSuccessfulDocument": None, "lastSuccessAt": None, "lastApiStatus": None,
                       "retryAttempt": 0, "retryDelay": 0.0}

    def _report_progress(self, operation: str, completed: int | None = None,
                         total: int | None = None, item: str | None = None) -> None:
        self._operation = operation
        if self._on_progress:
            self._on_progress(operation=operation, completed=completed, total=total, item=item)

    def _publish_stats(self, **changes) -> None:
        """What the heartbeat says beyond counts: which document, what phase (a live request, a retry
        wait, a breaker cooldown, or between documents), the last success and the breaker states."""
        self._stats.update(changes)
        if self._on_progress:
            st = dict(self._stats)
            st["pendingRetry"] = len(self._retry_ctx)
            st["breakers"] = {k: b.state for k, b in self._vr.BREAKERS.items()}
            self._on_progress(stats=st)

    # -- plumbing ---------------------------------------------------------
    def _x(self, fn, operation: str | None = None, request_count: int = 1):
        """Run one API attempt under retry policy, counting retries as activity."""
        _stop_check()
        operation = operation or self._operation
        attempt = 0
        def counted():
            nonlocal attempt
            _stop_check()
            if self._file_deadline and time.monotonic() > self._file_deadline:
                # RetryBudgetExceeded, not TimeoutError: the ladder does not retry it and the verifier
                # classes it a transient failure -- the file is unverified now and tried again later.
                from resilience import RetryBudgetExceeded
                raise RetryBudgetExceeded("this file's time budget ran out; recorded as unverified",
                                          None, attempt, 0.0)
            attempt += 1
            count = request_count() if callable(request_count) else request_count
            if self._on_api_attempt:
                self._on_api_attempt("start", operation=operation, request_count=count,
                                     attempt=attempt)
            self._stats.update(phase="request", retryAttempt=attempt)
            try:
                result = fn()
            except Exception as exc:
                self._stats.update(phase="retry-wait", lastApiStatus=self._vr.classify(exc).status or type(exc).__name__)
                if self._on_api_attempt:
                    self._on_api_attempt("finish", operation=operation, request_count=count,
                                         attempt=attempt, error=f"{type(exc).__name__}: {str(exc)[:180]}")
                raise
            else:
                self._stats.update(phase="compare", lastApiStatus=200)
                if self._on_api_attempt:
                    self._on_api_attempt("finish", operation=operation, request_count=count,
                                         attempt=attempt)
                return result
        return self._retry(counted)()

    def _translate(self, addr: str) -> str:
        # A secondary calendar named as a guest maps through its calendar mapping, as
        # calendar_engine._map_address maps it; a room through the room the run made on the target (c06's
        # "Ward Hall" read as a different guest, a. -> b., 18 Nov 2026).
        if not addr:
            return addr
        return (self.db.resolve_identity(addr)
                or self.db.target_for_source_id(addr.lower(), ("calendar", "group", "resource")) or addr).lower()

    def _pairs(self, type_: str, sample: bool = False) -> list[tuple[str, str, str | None]]:
        """Everything the ledger paired -- or, with `sample`, the part of it to open and compare.
        Lookups (which target ids the ledger knows, task ids, calendars) always take the whole."""
        rows = [(r["source_id"], r["target_id"], r["source_name"]) for r in self.db.conn.execute(
            "SELECT source_id, target_id, source_name FROM id_mapping WHERE source_user=? AND type=? AND source_id NOT IN "
            "(SELECT item_id FROM audit_log WHERE source_user=? AND status=?)", (self.src_user, type_, self.src_user, HANDED_OVER))]
        if not sample:
            return rows
        use = _sample(rows, self.limit)
        self._picked[type_] = (len(use), len(rows))
        return use

    def _note_sample(self, res: dict, *types: str) -> None:
        n = sum(self._picked.get(t, (0, 0))[0] for t in types)
        m = sum(self._picked.get(t, (0, 0))[1] for t in types)
        if self.limit and n < m:
            res["sampled"] = {"checked": n, "of": m}
            res["notes"].append(f"checked {n} of {m} items -- an evenly spaced sample of up to {self.limit} of each kind")

    def _failed(self, types: tuple[str, ...]) -> list[dict]:
        """Items the engine tried and failed to copy -- INCLUDING a whole service that
        failed for this user, which migrate_user records under the service's own name
        ('drive', 'gmail', ...). Missing that is how a run that copied nothing at all
        would read as identical."""
        q = ",".join("?" * len(types))
        items = types[:-1]          # every caller ends `types` with the service's own name
        rows = self.db.conn.execute(
            f"SELECT id, item_id, item_type, error_message, timestamp FROM audit_log WHERE source_user=? "
            f"AND status LIKE 'FAILED%' AND item_type IN ({q})", (self.src_user, *types)).fetchall()
        out = []
        from config import owed_to_dms
        for r in rows:
            if owed_to_dms(r["item_type"], r["error_message"] or ""):
                continue            # left to the DMS by the operator's choice: owed, counted by the coverage note
            # An item that failed once and is MAPPED now was copied since (a later run, or a repair): its old
            # failure row is history, not a gap. info@'s repair delivered 137 held messages and the check
            # still listed all 168 as not copied (7 Nov 2026).
            if r["item_type"] != types[-1] and self.db.get_target_id(self.src_user, r["item_id"], r["item_type"]):
                # Only a mapping written AFTER the failure counts as the recovery: an earlier copy followed by
                # a failed later one, a tie at second resolution, or an unreadable time all keep the failure.
                m = self.db.conn.execute(
                    "SELECT created_at FROM id_mapping WHERE source_user=? AND source_id=? AND type=?",
                    (self.src_user, r["item_id"], r["item_type"])).fetchone()
                if m is None or (m["created_at"] and r["timestamp"] and m["created_at"][:1].isdigit()
                                 and m["created_at"] > r["timestamp"]):
                    continue
            if r["item_type"] == types[-1] and self.db.conn.execute(
                    f"SELECT 1 FROM audit_log WHERE source_user=? AND status='SUCCESS' AND (timestamp>? OR id>?) "
                    f"AND item_type IN ({','.join('?' * len(items))}) LIMIT 1",
                    (self.src_user, r["timestamp"], r["id"], *items)).fetchone():
                # The service failed once, and a later run of it copied items. "Later" is a later second OR a
                # row written after the failure row: a repair inside one second of the failure left a tie, and
                # the user stayed FAILED half the time (test_interrupted_mail_is_recovered_inside_original_job).
                # An item row that already existed is only updated, keeps its id and still needs the later second.
                continue
            out.append({"id": r["item_id"], "type": r["item_type"], "error": (r["error_message"] or "")[:200]})
        return out

    @staticmethod
    def _blank() -> dict:
        return {"checked": 0, "identical": 0, "differences": [], "missing": [], "extras": [],
                "duplicates": [], "notCopied": [], "errors": [], "notes": [], "unverified": []}

    # -- Drive ------------------------------------------------------------
    def _drive_reads_all(self, kind, jobs, src, tgt, sc, tc) -> list[dict]:
        """The slow reads of one metadata window's files -- folder paths, content, the links inside, sharing --
        VERIFY_DRIVE_WORKERS at a time (default 6). One at a time, a 1,238-file Drive took 20-170 min at ~1 s a
        call while the box sat idle (account 3, 7 Nov 2026). Results come back in the window's order; all
        accounting stays on the caller's thread."""
        workers = max(1, min(len(jobs), _drive_file_workers()))
        self._ensure_acl_sets()          # once, here: a copy that loaded them would load them per file
        if workers == 1:
            return [self._drive_reads(kind, sid, tid, sm, tm, src, tgt, sc, tc) for sid, tid, sm, tm in jobs]
        from concurrent.futures import ThreadPoolExecutor

        def one(job):
            _stop_check()
            # AuthManager caches transports per thread: each worker resolves its own clients.
            return self._drive_reads(kind, *job, self.auth.source_drive(self.src_user),
                                     self.auth.target_drive(self.tgt_user), sc, tc)
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="verify-drive-file") as pool:
            return list(pool.map(one, jobs))

    def _drive_reads(self, kind, sid, tid, sm, tm, src, tgt, sc, tc) -> dict:
        """Every READ one paired item needs, on a shallow copy of this verifier so the per-file budget
        (_file_deadline) and the not-owner flag belong to this file alone. Writes nothing to the result."""
        w = copy.copy(self)
        w._file_deadline, w._not_owner = None, False
        local = Verifier._blank()
        out = {"local": local, "reused": None, "content": [], "links": [], "linkError": None}
        handed = sm.get("ownedByMe") is False and handed_to(sm, self.src_user, self.settings.source_domain)
        carried_in = sm.get("ownedByMe") is False and not handed
        # From another organisation's shared drive (shared_drives.ours): that drive's people are not the copy's.
        theirs = bool(sm.get("driveId")) and self._shared.drive_of(sid) is None
        if theirs:
            w._not_owner, local["not_owner"] = True, 1
        # A file shared into this mailbox belongs to another source user. Its source-side ancestor path
        # is not readable or meaningful to the copy, and the ACL is deliberately not migrated on behalf
        # of this user. Avoid repeated parent and permission calls for that out-of-scope metadata.
        out["sp"] = sp = "" if carried_in or theirs else w._drive_path(src, sid, sc, top=self._top)
        out["tp"] = tp = w._drive_path(tgt, tid, tc)
        from drive_engine import closed_file      # its copy lies one folder deeper: verification_coverage.structure looks there
        out["diffs"] = compare_drive_file(sm, tm, tp if closed_file(sm) or sp != tp and w._in_its_folder(sid, sm, tm) else sp, tp)
        out["ev"] = ev = {"kind": kind, "name": sm.get("name"), "path": sp, "opened": False, "source": sid}
        w._publish_stats(currentDocument=sid, currentMime=sm.get("mimeType"), currentSince=time.time(),
                         phase="compare")
        if kind == "file":
            reused = drive_content_cache_get(self.db, self.src_user, sid, tid, sm, tm)
            if reused is not None:
                out["reused"] = reused
            else:
                out["content"] = w._content(src, tgt, sid, tid, sm, tm, ev)
                if not ev.get("error"):
                    drive_content_cache_put(self.db, self.src_user, sid, tid, sm, tm, out["content"], ev)
            if getattr(self.settings, "rewrite_drive_links", False):
                try:
                    out["links"] = w._native_links(tid, sm)
                except Exception as exc:      # noqa: BLE001 - unread is INCOMPLETE, never a pass
                    out["linkError"] = f"file {sid}: the links inside could not be read: {error_detail(exc)}"
        out["carriedIn"] = carried_in
        out["sharing"] = [] if carried_in or theirs else w._sharing(src, tgt, sid, tid, local, bool(handed))
        out["notOwner"] = bool(getattr(w, "_not_owner", False))
        return out

    # A source edit explains a file's new bytes, size, time, name, settings and native content -- never its sharing, place
    # or type.
    _EDIT_EXPLAINS = ("MD5 differs", "size differs", "modified time not preserved", "name differs", "setting not carried")

    def carried(self, sid) -> str | None:
        """The time of the newest version of an old file that the ledger says was carried."""
        carried = self.__dict__.setdefault("_carried_versions", {})
        if self.src_user not in carried:
            carried[self.src_user] = dict(self.db.conn.execute(
                "SELECT item_id, MAX(modified_time) FROM audit_log WHERE source_user=? AND item_type='file' "
                "AND status='SUCCESS' AND modified_time IS NOT NULL GROUP BY item_id", (self.src_user,)).fetchall())
        return carried[self.src_user].get(sid)

    @functools.cached_property
    def seen(self) -> Seen:
        """What this check reads on its way, one service at a time (run), for set_apart."""
        return Seen()

    def _edited_on_source(self, sid, sm, diffs, content) -> str | None:
        """While the client still works in the old Workspace, a file it edits after the copy reads as differing until
        the next catch-up copies it (infinexcreation.com's "Infinex Sales&Cost" Sheet, 27 Dec 2026, lesson 144).
        Named for what it is when the source is newer than the version the ledger says was carried and every
        difference is one an edit makes; a grant, a folder or a type that differs stays a finding of its own."""
        if not diffs or any(d not in content and not d.startswith(self._EDIT_EXPLAINS) for d in diffs):
            return None
        was, now = self.carried(sid), sm.get("modifiedTime") or ""
        if not was or now[:19] <= was[:19]:
            return None
        return f"edited on the source after the copy: {now} > carried {was}; the next catch-up copies it"

    def _drive_merge(self, kind, sid, tid, sm, tm, r, res, target_keys) -> None:
        """Fold one item's reads into the result, in order, on the caller's thread."""
        local = r["local"]
        res["errors"] += local["errors"]
        if local.get("not_owner"):
            res["not_owner"] = res.get("not_owner", 0) + local["not_owner"]
        if local.get("sharing"):
            sh = res.setdefault("sharing", {"filesCompared": 0, "matched": 0, "notReproduced": 0, "owed": 0})
            for k, v in local["sharing"].items():
                sh[k] = sh.get(k, 0) + v
        sp, tp, diffs, ev = r["sp"], r["tp"], list(r["diffs"]), r["ev"]
        unverified, err_text, content = None, None, []
        if kind == "file":
            target_keys[(tp, tm.get("name"), tm.get("md5Checksum"))] = tid
            reused = r["reused"]
            if reused is not None:
                diffs += reused["diffs"]
                content = reused["diffs"]
                ev.update(reused["ev"])
                ev.update(reused=True, how=f"{reused['ev'].get('how', 'compared')} -- neither copy has "
                                           f"changed since {reused['at']}, so that comparison is reused")
                res["contentReused"] = res.get("contentReused", 0) + 1
            else:
                content = r["content"]
                diffs += content
            from copy_resolution import remember_content
            remember_content(self, sid, tid, sm, tm, ev, content)
            unverified = ev.pop("unverified", None)
            if ev.get("error"):
                err_text = f"file {sid}: {ev.pop('error')}"
                res["errors"].append(err_text)
            elif sid in self._known_unverified:
                self._unverified.resolve(self.src_user, "drive", sid)    # compared now
            if r["linkError"]:
                res["errors"].append(r["linkError"])
            diffs += r["links"]
        if r["carriedIn"]:
            # Carried in: owned by someone outside the source and shared with this
            # user, copied for them (drive_engine._walk_shared_with_me). The copy is
            # theirs, in their Drive; the owner's folder and sharing stay with the
            # owner's original -- by design, not a difference (live, dharan.gov.np).
            res["carriedIn"] = res.get("carriedIn", 0) + 1
            diffs = [d for d in diffs if not d.startswith("folder path differs")]
        elif r["notOwner"]:
            diffs = [d for d in diffs if not d.startswith("folder path differs")]
        diffs += r["sharing"]
        record = {"service": "drive", **ev}
        self.evidence.append(record)
        entry = None
        edited = self._edited_on_source(sid, sm, diffs, content)
        if edited:
            diffs.insert(0, edited)
        if diffs:
            entry = {"item": sm.get("name"), "path": sp, "source": sid, "target": tid, "diffs": diffs}
            res["differences"].append(entry)
        if unverified is not None:
            # The content was NOT compared: whatever else matched, this file is not "identical".
            self._note_unverified(res, sid, tid, sm, tm, record, unverified, err_text, entry,
                                  [d for d in diffs if d not in content])
        elif not diffs:
            res["identical"] += 1
            self._stats["identical"] += 1
        else:
            self._stats["different"] += 1
        if unverified is None:
            self._stats["verified"] += 1
            self._publish_stats(lastSuccessfulDocument=sid, lastSuccessAt=time.time(), phase="compare",
                                currentDocument=None, currentMime=None, currentSince=None)

    def _remember_drive_permissions(self, svc, fid, metadata):
        if "permissions" in metadata:
            if not hasattr(self, "_drive_permission_cache"):
                self._drive_permission_cache = {}
            # Keyed by file id alone -- ids are unique across both tenants -- so a worker thread
            # with its own client (verify_drive_workers) finds what the batch read stored.
            self._drive_permission_cache[fid] = metadata.pop("permissions")
        return metadata

    def _drive_meta(self, svc, fid):
        try:
            metadata = self._x(lambda: svc.files().get(
                fileId=fid, supportsAllDrives=True, fields=DRIVE_META_FIELDS).execute())
        except Exception as exc:
            if getattr(getattr(exc, "resp", None), "status", None) != 403:
                raise
            # Some carried-in files expose metadata but not their ACL field.
            metadata = self._x(lambda: svc.files().get(
                fileId=fid, supportsAllDrives=True,
                fields=DRIVE_META_FIELDS.split(",permissions(", 1)[0]).execute())
        return self._remember_drive_permissions(svc, fid, metadata)

    def _drive_meta_many(self, svc, ids, side):
        """Read a bounded window of metadata and ACLs together, keyed by file ID.

        Media reads stay independent. A failed or missing batch response never
        drops an item: the caller handles its error or retries the normal read.
        """
        factory = getattr(svc, "new_batch_http_request", None)
        if not callable(factory) or not ids:
            return {}, {}
        result, errors = {}, {}
        def received(request_id, response, error):
            if error is not None:
                errors[request_id] = error
            elif response is not None:
                result[request_id] = self._remember_drive_permissions(svc, request_id, response)
        try:
            batch = factory(callback=received)
            for fid in ids:
                batch.add(svc.files().get(fileId=fid, supportsAllDrives=True,
                                         fields=DRIVE_META_FIELDS), request_id=fid)
            self._x(batch.execute, operation=f"Drive {side} metadata batch", request_count=len(ids))
        except Exception:
            # All operations are reads, so falling back after an ambiguous
            # transport failure is safe and preserves per-item retry policy.
            return {}, {}
        return result, errors

    def _drive_meta_from_batch(self, svc, fid, result, errors):
        if fid in result:
            return result[fid]
        error = errors.get(fid)
        status = getattr(getattr(error, "resp", None), "status", None)
        if error is not None and status not in (403, 408, 429, 500, 502, 503, 504):
            raise error
        return self._drive_meta(svc, fid)

    _top: dict = {}
    _theirs: frozenset = frozenset()      # handed to this person, and the copy is still a colleague's

    def _in_its_folder(self, sid: str, sm: dict, tm: dict) -> bool:
        """It lies in the copy of the folder it lies in on the old side. Where that one lies is a finding of its own, or has a
        reason; read off the two paths it was one of everything in it too, and no repair could end it (lesson 301). Of what
        lies in no folder that its owner is shown: it is where Bitport put it, as in verification_coverage.structure."""
        up, here = ((m.get("parents") or [None])[0] for m in (sm, tm))
        if not up:
            return bool(here) and self.db.conn.execute("SELECT 1 FROM id_mapping WHERE source_user=? AND source_id=? AND parent_target_id=?",
                                                       (self.src_user, sid, here)).fetchone() is not None
        return any(c["target_id"] == here and not c["outdated"] for c in self.db.copies_of(up, ("folder",)))

    def _decided(self, status: str) -> frozenset:
        return frozenset(r[0] for r in self.db.conn.execute(
            "SELECT item_id FROM audit_log WHERE source_user=? AND status=?", (self.src_user, status)))

    def at_top(self) -> dict[str, str]:
        """{item: status} of what lies at the top of its owner's Drive for a reason the report names: its folder belongs to
        somebody who is not migrated, or its owner may not write in it (repair.place_unreached)."""
        return dict(self.db.conn.execute("SELECT item_id, status FROM audit_log WHERE source_user=? AND item_type='placement' "
                                         "AND status<>'SUCCESS'", (self.src_user,)).fetchall())

    def _drive_path(self, svc, fid, cache: dict, budget_sec: float | None = None, top=()) -> str:
        # The walk is bounded per file: one file whose parents keep failing held the stray
        # check for 40+ minutes (info@, 3 Nov 2026). Running out of budget is an error for that
        # file, never a guessed path.
        deadline = time.monotonic() + budget_sec if budget_sec else None
        parts, cur, guard = [], fid, 0
        while cur and guard < 200:
            if deadline and time.monotonic() > deadline:
                raise TimeoutError(f"path of {fid} not read within {budget_sec:.0f}s")
            guard += 1
            if cur not in cache:
                cache[cur] = self._drive_meta(svc, cur)
            m = cache[cur]
            parents = m.get("parents") or []
            if not parents and cur != fid:
                # My Drive itself is not part of the path, nor a colleague's folder, the last one this person sees; a folder
                # of their own that lies in no other is.
                if m.get("ownedByMe") and "root" not in cache:
                    cache["root"] = self._drive_meta(svc, "root")
                if not m.get("ownedByMe") or cur in self._theirs or cur == cache["root"].get("id"):
                    break
            parts.append(m.get("name") or "")
            if not parents or cur in top:
                break
            cur = parents[0]
        return "/" + "/".join(reversed(parts))

    def _download(self, svc, fid) -> bytes:
        try:
            return self._x(lambda: svc.files().get_media(fileId=fid, supportsAllDrives=True).execute())
        except Exception as exc:
            if "cannotDownloadAbusiveFile" not in error_detail(exc):
                raise
            # Read only, no execution or unpacking of the flagged content.
            return self._x(lambda: svc.files().get_media(fileId=fid, supportsAllDrives=True,
                                                        acknowledgeAbuse=True).execute())

    def _download_digest(self, svc, fid) -> dict:
        """Compare Drive bytes through a bounded 1 MiB downloader, never whole-file buffers."""
        def drain(acknowledge=False):
            kwargs = {"fileId": fid, "supportsAllDrives": True}
            if acknowledge:
                kwargs["acknowledgeAbuse"] = True
            request = svc.files().get_media(**kwargs)
            sink = _HashSink()
            downloader = MediaIoBaseDownload(sink, request, chunksize=1 << 20)
            done = False
            while not done:
                _, done = self._x(downloader.next_chunk, operation="Drive binary verification download")
            return sink.result()
        try:
            return drain()
        except Exception as exc:
            if "cannotDownloadAbusiveFile" not in error_detail(exc):
                raise
            return drain(acknowledge=True)

    def _export(self, svc, fid, mime) -> bytes:
        return self._x(lambda: svc.files().export_media(fileId=fid, mimeType=mime).execute())

    def _note_unverified(self, res, sid, tid, sm, tm, ev, failure, err_text, entry, other_diffs) -> None:
        """A file whose content was not compared. Recorded in the result (so the service cannot be
        IDENTICAL), in the ledger (so a restart keeps it and the next pass retries it) and, when the
        cause was transient, queued for this run's retry pass."""
        mime = sm.get("mimeType") or ""
        attempts = self._unverified.record(self.src_user, "drive", sid, tid, mime, failure)
        row = {"source": sid, "target": tid, "name": sm.get("name"), "mime": mime, "state": failure.state,
               "status": failure.status, "endpoint": failure.endpoint, "attempts": attempts}
        res["unverified"].append(row)
        self._stats["unverified"] += 1
        if failure.transient:
            self._retry_ctx[sid] = {"row": row, "tid": tid, "sm": sm, "tm": tm, "ev": ev, "err": err_text,
                                    "entry": entry, "other": other_diffs}
        self._publish_stats(phase="compare")

    def _retry_unverified(self, res) -> None:
        """Compare again the files that failed on a transient fault, after a cooldown, up to
        VERIFY_RETRY_PASSES times. A file still failing stays UNVERIFIED (and the service INCOMPLETE);
        one that now compares is counted as what it is -- identical or different -- and its error
        and ledger row are removed. Nothing here writes to either tenant."""
        passes = int(os.getenv("VERIFY_RETRY_PASSES", "2"))
        wait = float(os.getenv("VERIFY_RETRY_WAIT_SEC", "90"))
        for n in range(1, passes + 1):
            if not self._retry_ctx:
                return
            self._publish_stats(phase="circuit-cooldown", retryAttempt=n, retryDelay=wait)
            end = time.monotonic() + wait
            while time.monotonic() < end:
                _stop_check()
                time.sleep(min(2.0, max(end - time.monotonic(), 0)))
            todo = list(self._retry_ctx.items())
            for i, (sid, ctx) in enumerate(todo):
                self._report_progress("Drive retry unverified", i, len(todo), f"file {sid}")
                ev2: dict = {}
                self._publish_stats(currentDocument=sid, currentMime=ctx["sm"].get("mimeType"),
                                    currentSince=time.time(), phase="compare", retryAttempt=n)
                # A file that ran out of its time budget is not helped by a SHORTER one: ward18@ and ward19@'s 3.6 MB
                # Sheets failed 300 s, then twice 120 s, and stayed unverified (account 3, 15 Nov 2026). It gets
                # double the document budget on each pass; a transient error keeps the short retry budget.
                slow = "time budget ran out" in str(ctx.get("err") or "")
                v = self._inside(sid, res)
                v._file_deadline = time.monotonic() + (
                    float(os.getenv("VERIFY_DOC_BUDGET_SEC", "300")) * 2 ** n if slow
                    else float(os.getenv("VERIFY_RETRY_FILE_BUDGET_SEC", "120")))
                try:
                    content = v._content(v.auth.source_drive(v.src_user), v.auth.target_drive(v.tgt_user), sid, ctx["tid"],
                                         ctx["sm"], ctx["tm"], ev2)
                finally:
                    v._file_deadline = None
                failure = ev2.get("unverified")
                if failure is not None:
                    ctx["row"]["attempts"] = self._unverified.record(self.src_user, "drive", sid, ctx["tid"],
                                                                     ctx["row"]["mime"], failure)
                    ctx["row"].update(state=failure.state, status=failure.status)
                    if not failure.transient:
                        del self._retry_ctx[sid]
                    continue
                del self._retry_ctx[sid]
                self._unverified.resolve(self.src_user, "drive", sid)
                res["unverified"].remove(ctx["row"])
                if ctx["err"] in res["errors"]:
                    res["errors"].remove(ctx["err"])
                self._stats["unverified"] -= 1
                self._stats["verified"] += 1
                ctx["ev"].update(ev2, retried=True)
                ctx["ev"].pop("error", None)
                if content or ctx["entry"] is not None:
                    if ctx["entry"] is None:
                        ctx["entry"] = {"item": ctx["sm"].get("name"), "path": ctx["ev"].get("path"),
                                        "source": sid, "target": ctx["tid"], "diffs": []}
                        res["differences"].append(ctx["entry"])
                    ctx["entry"]["diffs"] = list(ctx["entry"]["diffs"]) + list(content)
                    self._stats["different"] += 1
                else:
                    res["identical"] += 1
                    self._stats["identical"] += 1
                self._publish_stats(lastSuccessfulDocument=sid, lastSuccessAt=time.time(),
                                    currentDocument=None, currentMime=None, currentSince=None)

    def drive(self) -> dict:
        res = self._blank()
        tgt = self.auth.target_drive(self.tgt_user)
        sc, tc = self.seen.old_items, self.seen.new_items = {}, {}
        self._top, self._theirs = self.at_top(), self._decided(WITH_A_COLLEAGUE)
        self._known_unverified = {r["source_id"] for r in self._unverified.pending(self.src_user, "drive")}
        # Every target the ledger knows -- not only the ones opened below -- so a sampled
        # run does not mistake the rest of the migration for strays.
        # Shortcuts too: a migrated shortcut is mapped as one, and leaving it out
        # reported every copied shortcut as a stray (live: fiona's shortcut-to-deep-file).
        seen_targets = set(self.db.mapped_ids(self.src_user, DRIVE_ITEM_TYPES).values())
        target_keys = {}
        for kind in ("folder", "file"):
            pairs = self._pairs(kind, sample=True)
            operation = f"Drive compare {kind}s"
            self._report_progress(operation, 0, len(pairs))
            for v, window_start, window in self._windows(pairs, res):
                old, new = v.auth.source_drive(v.src_user), v.auth.target_drive(v.tgt_user)
                # Unconsumed ACLs from the previous window (carried-in items read none) are dropped here;
                # every worker of that window has finished before this read.
                v._drive_permission_cache, v._operation = {}, operation
                source_meta, source_errors = v._drive_meta_many(old, [s for s, t, _ in window if s != t], "source")
                target_meta, target_errors = v._drive_meta_many(new, [t for s, t, _ in window if s != t], "target")
                jobs = []
                for offset, (sid, tid, recorded_name) in enumerate(window):
                    self._report_progress(operation, window_start + offset, len(pairs), f"item {sid}")
                    res["checked"] += 1
                    if sid == tid:
                        res["onBothSides"] = res.get("onBothSides", 0) + 1
                        # MOVED, not copied (drive_engine._sync_move): the source no longer
                        # holds it, and what is on the target IS the file -- one id, its own
                        # history. So it is checked there: present, not binned, its name.
                        v._check_moved(new, sid, recorded_name, res)
                        continue
                    try:
                        sm = v._drive_meta_from_batch(old, sid, source_meta, source_errors)
                        sc[sid] = sm
                    except Exception as exc:      # noqa: BLE001
                        if _gone_from_source(exc, res):
                            if kind == "file":
                                from copy_resolution import record
                                record(self, res, sid, tid, source_unreadable=True)
                            continue
                        res["errors"].append(f"{kind} {sid}: could not read the SOURCE: {error_detail(exc)}")
                        if kind == "file":
                            from copy_resolution import record
                            record(self, res, sid, tid, source_unreadable=True)
                        continue
                    try:
                        tm = v._drive_meta_from_batch(new, tid, target_meta, target_errors)
                        tc[tid] = tm
                    except Exception as exc:      # noqa: BLE001
                        if sm.get("trashed"):
                            _gone(res)
                        elif _is_not_found(exc):
                            res["missing"].append({"source": sid, "target": tid, "name": sm.get("name"),
                                                   "why": f"not on the target ({str(exc)[:80]})"})
                        else:
                            res["errors"].append(f"file {tid}: could not read the TARGET: {error_detail(exc)}")
                        continue
                    if tm.get("trashed") and sm.get("trashed"):
                        # Binned on the source too, and the mirror carried it across: the
                        # copy is where its original is (11 of seeduser200's, 2026-10-10).
                        res["identical"] += 1
                        continue
                    if sm.get("trashed"):
                        # Binned there since, and its copy stays. What was changed between the last catch-up and the bin no
                        # catch-up brings and no repair touches: it read as a difference for good (lesson 300).
                        _gone(res)
                        continue
                    if tm.get("trashed"):
                        res["missing"].append({"source": sid, "target": tid, "name": sm.get("name"), "why": "in the target's trash"})
                        continue
                    jobs.append((sid, tid, sm, tm))
                res["onBothSides"] = res.get("onBothSides", 0) + len(jobs)
                for (sid, tid, sm, tm), r in zip(jobs, v._drive_reads_all(kind, jobs, old, new, sc, tc)):
                    self._drive_merge(kind, sid, tid, sm, tm, r, res, target_keys)
            self._report_progress(operation, len(pairs), len(pairs))
        # The compare loop is over: no document is "current" any more. It used to keep showing the last file
        # with a timer that grew through the stray check and the comment phase, and read as a 22-minute hang
        # on info@ (7 Nov 2026) when the document itself had finished in seconds.
        self._publish_stats(currentDocument=None, currentMime=None, currentSince=None)
        self._retry_unverified(res)
        # Strays and duplicates on the target the ledger would never mention.
        try:
            extra = self._target_files(tgt)
            stray_op = "Drive stray check (target files the ledger does not map)"
            scanned = 0
            # Bitport's own, not strays (infinexcreation.com, 26 Dec 2026: 15 read as extras, lesson 117).
            link_shortcuts, linked = self.db.own_shortcuts(), 0
            for f in extra:
                _stop_check()      # lesson 15: this loop ignored Stop for 12 minutes (killed by hand)
                if scanned % 10 == 0:
                    self._report_progress(stray_op, scanned, item=f"file {f.get('id', '?')}")
                scanned += 1
                if f["id"] in seen_targets:
                    continue
                if f["id"] in link_shortcuts:
                    linked += 1
                    continue
                try:
                    receipt = self.db.conn.execute("SELECT state,detail FROM finding_repair_actions WHERE source_user=? "
                        "AND item_id=? AND service='drive-duplicate'", (self.src_user, f["id"])).fetchone()
                except Exception:
                    receipt = None
                if receipt and receipt["state"] == "QUARANTINED":
                    detail = json.loads(receipt["detail"])
                    try:
                        current = self._drive_meta(tgt, f["id"])
                        canonical = self._drive_meta(tgt, detail["canonical"])
                        same = bool(current.get("md5Checksum") and current.get("md5Checksum") == canonical.get("md5Checksum"))
                        if detail.get("native"):
                            from finding_repairs import _native_duplicate_equal
                            same = self._x(lambda: _native_duplicate_equal(self.auth, self.tgt_user, f["id"], detail["canonical"], current["mimeType"]))
                    except Exception as exc:      # noqa: BLE001 - one file, not the whole listing
                        # One quarantined copy too big to compare aborted the WHOLE target listing ("could not
                        # list the target's Drive", education@, 8 Nov 2026). It is this file's check that failed.
                        res["errors"].append(f"Quarantined duplicate {f['id']} could not be compared: {error_detail(exc)}")
                        continue
                    if (current.get("parents") == detail.get("originalParents")
                            and current.get("name") == detail.get("quarantinedName")
                            and current.get("ownedByMe") and not current.get("trashed") and same):
                        res.setdefault("quarantined", []).append({"target": f["id"], "name": f.get("name")})
                        res["notes"].append("Confirmed duplicate retained in target quarantine: " + f["id"])
                        continue
                    res["errors"].append("Quarantined duplicate changed or moved: " + f["id"])
                # A copy repair made of a target file before rewriting it, kept on purpose so the
                # repair can be undone (finding_repairs._backup) -- Bitport's own, not a stray.
                try:
                    kept = self.db.conn.execute(
                        "SELECT 1 FROM finding_repair_actions WHERE source_user=? AND service='drive-backup' "
                        "AND state='RETAINED' AND item_id LIKE ?", (self.src_user, "%:" + f["id"])).fetchone()
                except Exception:      # noqa: BLE001 - no repair has run: nothing retained
                    kept = None
                if kept:
                    res.setdefault("repairBackups", []).append({"target": f["id"], "name": f.get("name")})
                    res["notes"].append("Repair backup kept on purpose so a repair can be undone: " + f["id"])
                    continue
                try:
                    path = self._drive_path(tgt, f["id"], tc, budget_sec=float(os.getenv("VERIFY_PATH_BUDGET_SEC", "120")))
                except TimeoutError as exc:
                    res["errors"].append(f"target file {f['id']} not checked as a stray: {exc}")
                    continue
                key = (path, f.get("name"), f.get("md5Checksum"))
                if key in target_keys:
                    res["duplicates"].append({"target": f["id"], "name": f.get("name"), "path": key[0],
                                              "duplicateOf": target_keys[key]})
                else:
                    res["extras"].append({"target": f["id"], "name": f.get("name"), "path": key[0]})
                    self.seen.made[f["id"]] = tc[f["id"]].get("createdTime")
            self._report_progress(stray_op, scanned, item=f"complete after {scanned} file(s)")
            if linked:
                res["notes"].append(f"{linked} shortcut(s) Bitport made, in \"Shared with you by others\" for outsiders' files this "
                                    "person opens by link, or in a folder of theirs for a colleague's file: not counted")
        except Exception as exc:      # noqa: BLE001
            res["errors"].append(f"could not list the target's Drive: {error_detail(exc)}")
        self._note_sample(res, "folder", "file")
        sh = res.get("sharing")
        if sh and sh["notReproduced"]:
            res["notes"].append(f"sharing: {sh['matched']} grants matched; {sh['notReproduced']} were deliberately not "
                                "reproduced because the person has no account on the target")
        elif sh:
            res["notes"].append(f"sharing: all {sh['matched']} grants matched")
        if (n := len(self._decided(HANDED_OVER))):
            res["notes"].append(f"{n} item(s) handed to a colleague in the old Workspace since, who has a copy of their own: this "
                                "person's copy stays as it was that day, not compared")
        if res.get("not_owner"):
            res["sharingTheirs"] = res.pop("not_owner")
            res["notes"].append(f"{res['sharingTheirs']} file(s) shared with this user by someone "
                                "else: their sharing and folder belong to the owner, not compared")
        res["notCopied"] = self._failed(("file", "folder", "drive"))
        from migration_checks import drive_completion
        coverage = self._blank()
        drive_completion(self.auth, self.db, self.settings, self.src_user, self.tgt_user,
                         self._retry, persist=False, finding_result=coverage)
        for category in ("notCopied", "missing"):
            known = {i.get("id") or i.get("source") for i in res[category]}
            res[category].extend(i for i in coverage[category] if (i.get("id") or i.get("source")) not in known)
        res["errors"].extend(coverage["errors"])
        return res

    def _check_moved(self, tgt, fid: str, name: str | None, res: dict) -> None:
        try:
            tm = self._drive_meta(tgt, fid)
        except Exception as exc:      # noqa: BLE001
            if _is_not_found(exc):
                res["missing"].append({"source": fid, "target": fid, "name": name,
                                       "why": f"moved, but not on the target ({str(exc)[:80]})"})
            else:
                res["errors"].append(f"moved item {fid}: could not read the TARGET: {error_detail(exc)}")
            return
        if tm.get("trashed"):
            res["missing"].append({"source": fid, "target": fid, "name": name,
                                   "why": "moved, and in the target's trash"})
        elif name and tm.get("name") != name:
            res["differences"].append({"item": name, "path": "", "source": fid, "target": fid,
                                       "diffs": [f"moved, now named {tm.get('name')!r}"]})
        else:
            res["identical"] += 1
        self.evidence.append({"service": "drive", "kind": "file", "name": name,
                              "path": "", "opened": False, "moved": True})

    def _perms(self, svc, fid) -> list[dict]:
        cache = getattr(self, "_drive_permission_cache", {})
        if fid in cache:
            return as_called_now(cache.pop(fid))
        out, token, seen = [], None, set()
        while True:
            r = self._x(lambda t=token: svc.permissions().list(
                fileId=fid, supportsAllDrives=True, pageToken=t, pageSize=100,
                fields="nextPageToken,permissions(id,type,role,emailAddress,domain,deleted,expirationTime,view)").execute())
            out.extend(as_called_now(r.get("permissions", [])))
            token = r.get("nextPageToken")
            if not token:
                return out
            if token in seen:
                raise RuntimeError(f"permissions for {fid} repeated a page token")
            seen.add(token)

    def _sharing(self, src, tgt, sid, tid, res, handed=False) -> list[str]:
        """Compare who can see this item; returns the differences, and tallies the
        grants that were matched or deliberately not reproduced on `res`."""
        self._not_owner = False
        try:
            sp, tp = self._perms(src, sid), self._perms(tgt, tid)
        except Exception as exc:      # noqa: BLE001
            if "insufficientFilePermissions" in str(exc):
                # Shared WITH this user by someone else: its sharing and its folder are
                # the owner's, which this user cannot read -- nothing to compare.
                self._not_owner = True
                res["not_owner"] = res.get("not_owner", 0) + 1
                return []
            res["errors"].append(f"sharing of {sid}: could not be read: {error_detail(exc)}")
            return []
        self._ensure_acl_sets()
        if handed:
            sp = shares_since(sp, self.src_user, self.settings.source_domain)
        g = compare_grants(sp, tp, self._translate, self.settings.source_domain, self.settings.target_domain,
                           self._skipped_ids, sid, getattr(self, "_owed_ids", set()))
        sh = res.setdefault("sharing", {"filesCompared": 0, "matched": 0, "notReproduced": 0, "owed": 0})
        sh["filesCompared"] += 1
        sh["matched"] += g["matched"]
        sh["notReproduced"] += len(g["notReproduced"])
        sh["owed"] = sh.get("owed", 0) + g["owed"]
        return self._sharing_said(g)

    # Who is in the shared drive that the items at hand lie in and not in the other one, and Bitport's own account while it
    # manages the new one (_inside). Every file in a drive lists the drive's members with its own shares.
    _members_differ: frozenset = frozenset()
    _own_account: str | None = None

    def _sharing_said(self, g: dict) -> list[str]:
        left = lambda rows: [r for r in rows if tuple(r) not in self._members_differ      # noqa: E731
                             and (r[0], r[1]) != ("user", self._own_account)]
        return ([f"grant missing on the target: {m}" for m in left(g["missing"])]
                + [f"extra grant on the target (nobody granted it): {e}" for e in left(g["extra"]) if not self.old_account_gone(e[1])])

    @functools.cached_property
    def _shared(self):
        import shared_drives
        return shared_drives.Inside(self.auth, self.db, self.settings, self.src_user, self.tgt_user)

    def _inside(self, item: str, res: dict):
        """This check, for one item: where it lies in a shared drive, both drives are opened as somebody who is in them. The
        administrator, on whose records it stands, need not be: Google told them that nothing in the drive exists, and all of it
        read as deleted (lesson 268). What the two drives' members differ in is said here, once and not on every file. None,
        with the reason in `res`, for a drive that nobody can open."""
        drive = self._shared.drive_of(item)
        if drive is None:
            return self
        if drive not in self._drives:
            self._ensure_acl_sets()
            v = copy.copy(self)
            try:
                (old, was), (new, now) = self._shared.old(drive), self._shared.new(drive)
            except Exception as exc:      # noqa: BLE001 - unknown is not gone, and one drive must not cost the rest
                res["errors"].append(f"what lies in the shared drive {drive} could not be compared: {error_detail(exc)}")
                self._drives[drive] = None
                return None
            v.auth = self._shared.opened_as(was, now)
            self.seen.was[drive], self.seen.looks[drive] = "", sorted(json.dumps(p, sort_keys=True) for p in old or ())
            if old is not None and new is not None:      # one of them was deleted: its files say so
                g = compare_grants(old, new, self._translate, self.settings.source_domain, self.settings.target_domain,
                                   self._skipped_ids, drive, self._owed_ids)
                own = (self.settings.target_admin or "").lower()
                v._own_account = own if any(who["type"] == "user" and who.get("role") == "organizer"
                                            and (who.get("emailAddress") or "").lower() == own for who in new) else None
                diffs = v._sharing_said(g)
                v._members_differ = frozenset(tuple(r) for k in ("missing", "notReproduced", "extra") for r in g[k])
                if diffs:
                    row = self.db.conn.execute("SELECT source_name, target_id FROM id_mapping WHERE type='shared_drive' "
                                               "AND source_id=?", (drive,)).fetchone()
                    res["differences"].append({"item": f"{row[0] or drive} (shared drive)", "source": drive, "target": row[1],
                                               "scope": "shared-drive", "diffs": diffs})
            self._drives[drive] = v
        return self._drives[drive]

    def _windows(self, pairs: list, res: dict):
        """(the check that reads them, their place in the list, 25 pairs at most), what lies in one shared drive together."""
        lots: dict = {}
        for pair in pairs:
            v = self._inside(pair[0], res)
            lots.setdefault(id(v), (v, []))[1].append(pair)
        at = 0
        for v, lot in lots.values():
            for start in range(0, len(lot) if v else 0, DRIVE_METADATA_BATCH_SIZE):
                yield v, at + start, lot[start:start + DRIVE_METADATA_BATCH_SIZE]
            at += len(lot)

    def _ensure_acl_sets(self) -> None:
        """The grants this user's migration deliberately did not make, read once per verifier."""
        if not hasattr(self, "_skipped_ids"):
            self._skipped_ids = {r["item_id"] for r in self.db.conn.execute(
                # OWED too: a share with a colleague not migrated yet is recorded and granted
                # once they arrive (repair.reapply_owed_grants) -- explained, not missing.
                "SELECT item_id FROM audit_log WHERE source_user=? AND item_type IN ('acl','shared_drive_member') "
                "AND (status LIKE 'SKIPPED%' OR status LIKE 'OWED%')",
                (self.src_user,))}
            self._owed_ids = {r["item_id"] for r in self.db.conn.execute(
                "SELECT item_id FROM audit_log WHERE source_user=? AND item_type='acl' AND status LIKE 'OWED%'",
                (self.src_user,))}
            # And who has no account there, on whosever records it says so: of each of them once (compare_grants).
            nobody = lambda status: {f"*:{r['item_id'].partition(':')[2].lower()}" for r in self.db.conn.execute(      # noqa: E731
                "SELECT item_id FROM audit_log WHERE item_type='acl' AND status>=? AND status<?", (status, status + "~"))}
            self._owed_ids |= nobody("OWED")
            self._skipped_ids |= nobody("SKIPPED") | self._owed_ids

    def _target_files(self, svc) -> list[dict]:
        import verification_inventory as vi

        if not vi.incremental_enabled():
            return self._target_files_full(svc)

        cache = vi.InventoryCache(self.db, self.src_user, self.tgt_user, "drive", "target")
        try:
            prior = cache.load()
        except Exception:
            prior = None
        if prior:
            old_marker, old_items = prior
            try:
                upserts, deletes, marker = self._drive_inventory_delta(svc, old_marker)
                old_items.update(upserts)
                for file_id in deletes:
                    old_items.pop(file_id, None)
                try:
                    cache.apply(marker, upserts, deletes)
                except Exception:
                    pass
                self._inventory_stats = getattr(self, "_inventory_stats", {})
                self._inventory_stats["drive.target"] = {
                    "mode": "incremental", "changed": len(upserts) + len(deletes),
                    "items": len(old_items),
                }
                return list(old_items.values())
            except Exception as exc:
                # An expired or malformed page token never licenses use of the old snapshot.
                fallback_reason = str(exc)[:160]
        else:
            fallback_reason = "inventory absent or version changed"

        marker = None
        try:
            response = self._x(lambda: svc.changes().getStartPageToken(
                userId="me", supportsAllDrives=True, fields="startPageToken").execute(),
                operation="Drive target inventory checkpoint")
            candidate = str(response.get("startPageToken") or "")
            marker = candidate if candidate else None
        except Exception:
            marker = None
        files = self._target_files_full(svc)
        if marker:
            items = {file["id"]: vi.drive_record(file) for file in files if file.get("id")}
            try:
                cache.replace(marker, items)
            except Exception:
                pass
        self._inventory_stats = getattr(self, "_inventory_stats", {})
        self._inventory_stats["drive.target"] = {
            "mode": "full", "changed": len(files), "items": len(files),
            "fallback": fallback_reason,
        }
        return files

    def _drive_inventory_delta(self, svc, start_marker: str):
        """Apply all Drive changes since a saved start page token."""
        token, seen, changes, marker = start_marker, set(), [], None
        while True:
            response = self._x(lambda t=token: svc.changes().list(
                userId="me", pageToken=t, pageSize=1000, includeItemsFromAllDrives=True,
                supportsAllDrives=True,
                fields="nextPageToken,newStartPageToken,changes(fileId,removed,file(id,name,mimeType,md5Checksum,trashed,ownedByMe,owners(emailAddress)))",
            ).execute(), operation="Drive target inventory changes")
            page = response.get("changes", []) or []
            changes.extend(page)
            if len(changes) > 100000:
                raise RuntimeError("Drive change window is too large; full inventory required")
            next_token = response.get("nextPageToken")
            if not next_token:
                marker = str(response.get("newStartPageToken") or "")
                if not marker:
                    raise RuntimeError("Drive changes response omitted its next start page token")
                break
            if next_token in seen:
                raise RuntimeError("Drive changes repeated a page token")
            seen.add(next_token)
            token = next_token

        import verification_inventory as vi
        upserts, deletes = {}, set()
        wanted_owner = self.tgt_user.lower()
        for change in changes:
            file_id = change.get("fileId")
            if not file_id:
                raise RuntimeError("Drive change omitted its file identity")
            if change.get("removed"):
                upserts.pop(file_id, None)
                deletes.add(file_id)
                continue
            file = change.get("file") or {}
            if not file.get("id") or file.get("id") != file_id:
                file = self._x(lambda i=file_id: svc.files().get(
                    fileId=i, supportsAllDrives=True,
                    fields="id,name,mimeType,md5Checksum,trashed,ownedByMe,owners(emailAddress)").execute(),
                    operation="Drive changed file metadata")
            owners = file.get("owners")
            if file.get("ownedByMe") is not None:
                owned = bool(file.get("ownedByMe"))
            elif owners is not None:
                owned = any((owner.get("emailAddress") or "").lower() == wanted_owner
                            for owner in owners)
            else:
                raise RuntimeError(f"Drive change for {file_id} omitted owner metadata")
            if (file.get("trashed") or not owned
                    or file.get("mimeType") == "application/vnd.google-apps.folder"):
                upserts.pop(file_id, None)
                deletes.add(file_id)
            else:
                deletes.discard(file_id)
                upserts[file_id] = vi.drive_record(file)
        return upserts, deletes, marker

    def _target_files_full(self, svc) -> list[dict]:
        return list(self._target_files_iter(svc))

    def _target_files_iter(self, svc) -> Iterator[dict]:
        """Every target file the user owns, page by page; a repeated page token stops it (the sweep, 27 Nov)."""
        token, seen_tokens, page, total = None, set(), 0, 0
        while True:
            _stop_check()
            page += 1
            operation = "Drive target inventory"
            self._report_progress(operation, total, item=f"page {page}")
            r = self._x(lambda t=token: svc.files().list(
                q="trashed=false and 'me' in owners", spaces="drive", pageSize=1000, pageToken=t,
                supportsAllDrives=True, fields="nextPageToken, files(id,name,mimeType,md5Checksum)").execute(),
                operation=operation)
            files = [f for f in r.get("files", []) if f.get("mimeType") != FOLDER]
            next_token = r.get("nextPageToken")
            if next_token and next_token in seen_tokens:
                raise RuntimeError(f"Drive target inventory repeated a page token after page {page}; "
                                   f"stopped after {total} files")
            for file in files:
                yield file
            total += len(files)
            if not next_token:
                return
            seen_tokens.add(next_token)
            token = next_token

    def _doc_budget(self):
        """A whole document, however many reads it takes, gets one wall-clock budget
        (VERIFY_DOC_BUDGET_SEC, 300s). Live (info@, 7 Nov 2026): one Google Doc held its user for
        1,352s -- each read inside the per-call retry limit, the document as a whole unbounded.
        A budget already running (the retry pass sets a shorter one) is left as it is."""
        import contextlib

        @contextlib.contextmanager
        def budget():
            if self._file_deadline is not None:
                yield
                return
            self._file_deadline = time.monotonic() + float(os.getenv("VERIFY_DOC_BUDGET_SEC", "300"))
            try:
                yield
            finally:
                self._file_deadline = None
        return budget()

    def _content(self, src, tgt, sid, tid, sm, tm, ev) -> list[str]:
        with _content_slot(), self._doc_budget():
            return self._content_unbounded(src, tgt, sid, tid, sm, tm, ev)

    def _content_unbounded(self, src, tgt, sid, tid, sm, tm, ev) -> list[str]:
        """Open BOTH files and compare what is inside them."""
        mime = sm.get("mimeType") or ""
        try:
            if mime == "application/vnd.google-apps.spreadsheet":
                from form_relink import linked_forms
                from native_repair import compare_sheets_streamed
                differences = compare_sheets_streamed(
                    self.auth.api("source", "sheets", self.src_user),
                    self.auth.api("target", "sheets", self.tgt_user), sid, tid,
                    self.db.target_for_source_id, fetch=lambda request: self._x(request.execute),
                    pace=lambda: self._native_pace("sheets", "read"),
                    # The operator's choice (2026-10-24): a linked Form over an identical Sheet.
                    linked_forms=lambda: self._x(lambda: linked_forms(self.auth, self.db, sid, tid)))
                ev.update(opened=True, how="native Sheet entered values, formulas, cell styles and structures; calculated results excluded",nativeFeaturesChecked=True,nativeFeaturesMatched=not differences)
                return differences
            if mime == "application/vnd.google-apps.form":
                # Rebuilt by the Forms API (native_api.copy_form), so compared the same way: without
                # this a Form was counted as native and never checked, and every user with one
                # stayed INCOMPLETE (esc.mrc, live 2026-10-31).
                from native_fidelity import compare_form
                differences = self._x(lambda: compare_form(self.auth.api("source", "forms", self.src_user),
                                                           self.auth.api("target", "forms", self.tgt_user), sid, tid))
                ev.update(opened=True, nativeFeaturesChecked=True, nativeFeaturesMatched=not differences,
                          how="Form title, description, quiz setting and every item with its options; "
                              "generated ids, past responses and the responses-Sheet link excluded")
                return differences
            if mime in ("application/vnd.google-apps.document", "application/vnd.google-apps.presentation"):
                from native_fidelity import compare_native, _fetch_image, _fetch_image_digest
                kind = "docs" if mime.endswith(".document") else "slides"
                # One breaker per API family: after a few documents fail on a Google 5xx the rest are
                # not sent for a cooldown (they are queued as unverified, never passed).
                differences,scope=self._vr.guarded(kind, lambda: self._x(
                    lambda: compare_native(self.auth,self.src_user,self.tgt_user,sid,tid,mime,self.db.target_for_source_id,
                                           pace=lambda: self._native_pace(kind, "read"),
                                           fetch=lambda u: _fetch_image(u, self._file_deadline),
                                           fetch_digest=lambda u: _fetch_image_digest(u, self._file_deadline))))
                ev.update(opened=True,how=scope,nativeFeaturesChecked=True,nativeFeaturesMatched=not differences)
                return differences
            if mime in NATIVE_EXPORT:
                a, b = self._export(src, sid, NATIVE_EXPORT[mime]), self._export(tgt, tid, NATIVE_EXPORT[mime])
                ev.update(opened=True, how=f"exported as {NATIVE_EXPORT[mime]}", bytes=len(a),
                          sha256=sha256(a)[:16])
                if a != b:
                    # The migration repoints a Doc's links at the copies on purpose, so the
                    # source put through the engine's own rewriter is what the target must be.
                    import link_rewrite
                    if link_rewrite.rewrite_bytes(a, copy_lookup(self.db, b))[0] == b:
                        ev["how"] += "; its Drive links repointed at the copies, as intended"
                        return []
                return [] if a == b else [f"content differs when exported ({len(a)} -> {len(b)} bytes)"]
            if mime == SCRIPT_MIME:
                # Exported as the project's JSON; each file's own id is new on every copy, so the project is
                # its files' names, types and code. Unchecked, every user with a script read INCOMPLETE
                # (c03, a. -> b., 18 Nov 2026).
                a, b = (script_files(self._export(side, i, SCRIPT_EXPORT)) for side, i in ((src, sid), (tgt, tid)))
                ev.update(opened=True, how="Apps Script project: every file's name, type and code",
                          nativeFeaturesChecked=True, nativeFeaturesMatched=a == b)
                return [] if a == b else [f"script project differs: {len(a)} file(s) -> {len(b)}, or their code"]
            if mime.startswith("application/vnd.google-apps."):
                ev["how"] = "not opened: this Google type has no text export"
                return []
            # Drive's md5Checksum is computed by Google from the bytes it stores, on each tenant. Equal
            # MD5 and size on both sides already says what downloading both would; downloading them
            # cost 71 of it.department's 103 minutes (2.6 GB, twice, through the box's uplink). Set
            # VERIFY_TRUST_MD5=0 to download and compare every byte as before.
            if (os.getenv("VERIFY_TRUST_MD5", "1").lower() not in ("0", "false", "no")
                    and sm.get("md5Checksum") and sm.get("md5Checksum") == tm.get("md5Checksum")
                    and str(sm.get("size")) == str(tm.get("size"))):
                ev.update(opened=False, how="identical by Drive's own MD5 and size on both tenants (not downloaded)")
                return []
            a, b = self._download_digest(src, sid), self._download_digest(tgt, tid)
            ev.update(opened=True, how="downloaded from both in bounded chunks and compared SHA-256 and size",
                      bytes=a["size"], sha256=a["sha256"][:16])
            out = []
            if sm.get("md5Checksum") and a["md5"] != sm["md5Checksum"]:
                out.append("the SOURCE download does not match its own MD5 (read error, not a migration fault)")
            if (a["sha256"], a["size"]) != (b["sha256"], b["size"]):
                out.append(f"content differs: sha256 {a['sha256'][:12]} -> {b['sha256'][:12]} ({a['size']} -> {b['size']} bytes)")
            return out
        except Exception as exc:      # noqa: BLE001
            failure = self._vr.classify(exc)
            ev["how"] = f"could not be opened: {error_detail(exc)}"
            ev["error"] = f"content could not be compared: {error_detail(exc)}"
            ev["unverified"] = failure      # drive() records it; it is never an identical
            return []

    def _native_links(self, tid, sm) -> list[str]:
        with _content_slot(), self._doc_budget():
            return self._native_links_unbounded(tid, sm)

    def _native_links_unbounded(self, tid, sm) -> list[str]:
        """A Doc, Sheet or Slide's links live inside it, where no export comparison sees
        them: ask the same builder the rewrite uses what it would still change on the
        TARGET copy -- a link still naming a migrated source file. Reads only."""
        from drive_engine import _NATIVE_KIND
        import link_rewrite
        k = _NATIVE_KIND.get(sm.get("mimeType") or "")
        if not k:
            return []
        n = self._x(lambda: link_rewrite.rewrite_native(
            k, self.auth.api("target", k, self.tgt_user), tid, self.db.target_for_source_id,
            pace=lambda op: self._native_pace(k, op), apply=False))
        return [f"{link_rewrite.OLD_LINKS_INSIDE}{n} rewrite(s) due)"] if n else []

    def _native_pace(self, kind: str, op: str) -> None:
        """This user's own per-minute quota AND the project's, as the engine paces its link
        rewrite (drive_engine: `pace`). The project bucket alone let one user's Sheets reads
        burst past Google's 60 a minute per user (live, finance@s.: 429 RESOURCE_EXHAUSTED,
        six retries spent, the Drive verdict left INCOMPLETE)."""
        from drive_engine import _native_project_limiter, _native_rate
        from resilience import RateLimiter
        with self._native_lock:
            lim = self._native_mine.setdefault((kind, op), RateLimiter(_native_rate(kind, op, 0)))
        lim.acquire()
        _native_project_limiter(kind, op).acquire()

    # -- Gmail ------------------------------------------------------------
    def _gmail_budget(self, side):
        import verify_gmail_quota
        with self._native_lock:
            if side not in self._gmail_budgets:
                user = self.src_user if side == "source" else self.tgt_user
                self._gmail_budgets[side] = verify_gmail_quota.for_mailbox(self.auth, self.settings, side, user)
            return self._gmail_budgets[side]

    def _label_names(self, svc) -> dict:
        r = self._x(lambda: svc.users().labels().list(userId="me").execute())
        return {l["id"]: l["name"] for l in r.get("labels", [])}

    def _raw(self, svc, mid) -> tuple[bytes, dict]:
        from verification_reads import gmail_raw
        return gmail_raw(svc, mid, self._x)

    def _receipts(self) -> dict[str, str]:
        """source message id -> target id the engine compared byte for byte as it wrote it
        (migration_checks.verify_written_mail: the target read back against the source still in
        memory). Gmail cannot change a message's content after it is written -- only its labels --
        so a receipt holds while both ids exist, and the check need not download either message
        again: it reads their labels, read state, date and Message-ID instead. Turned off with
        VERIFY_USE_RECEIPTS=0, which reads every message in full as before."""
        if os.getenv("VERIFY_USE_RECEIPTS", "1").lower() in ("0", "false", "no"):
            return {}
        try:
            return {sid: tid for sid, tid in self.db.conn.execute(
                "SELECT source_id, target_id FROM migration_item_receipts "
                "WHERE source_user=? AND service='gmail' AND status='VERIFIED'", (self.src_user,))}
        except Exception:      # noqa: BLE001 - no table yet: no receipts
            return {}

    def _head(self, svc, mid) -> tuple[bytes, dict]:
        """Labels, read state, date and the two headers the check needs -- no body."""
        return b"", self._x(lambda: svc.users().messages().get(
            userId="me", id=mid, format="metadata", metadataHeaders=list(RECEIPT_HEADERS)).execute())

    def _gmail_single(self, svc, mid, fmt, budget, cost, metadata_headers=None):
        def read():
            budget.acquire(cost, _stop_check)
            try:
                message = svc.users().messages().get(userId="me", id=mid, format=fmt,
                    **({"metadataHeaders": list(metadata_headers or RECEIPT_HEADERS)} if fmt != "raw" else {})).execute()
                if fmt != "raw":
                    return b"", message
                raw = message.get("raw", "")
                raw = raw if isinstance(raw, str) else raw.decode()
                return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)), message
            except Exception as exc:
                budget.penalise(exc)
                raise
        return self._x(read)

    def _raw_many(self, svc, message_ids: list[str], side: str, progress_offset: int = 0,
                  progress_total: int | None = None, fmt: str = "raw",
                  metadata_headers=None) -> tuple[dict[int, tuple[bytes, dict]], dict[int, Exception]]:
        """Read a bounded batch of raw messages, falling back for test/service adapters.

        Gmail has no collection-level raw export. The old loop made two synchronous HTTP
        round trips per message; a 39k-message mailbox therefore needed ~80k sequential
        requests. The discovery client can batch up to 100 reads into one HTTP exchange.
        Requests still count against Google quota, but latency and connection overhead drop
        sharply. Only 10 message bodies are held at a time, and individual errors remain
        attached to their source/target item.
        """
        values: dict[int, tuple[bytes, dict]] = {}
        errors: dict[int, Exception] = {}
        progress_total = progress_total if progress_total is not None else len(message_ids)
        from verify_gmail_quota import read_cost, is_quota_error
        budget = self._gmail_budget(side)
        cost = read_cost(fmt)
        if not hasattr(svc, "new_batch_http_request"):
            for index, message_id in enumerate(message_ids):
                operation = f"Gmail {side} {fmt} email reads"
                self._report_progress(operation, progress_offset + index, progress_total,
                                      f"email {message_id}")
                try:
                    values[index] = self._gmail_single(svc, message_id, fmt, budget, cost, metadata_headers)
                except Exception as exc:  # noqa: BLE001 - retain per-message failure
                    errors[index] = exc
            return values, errors

        def decode_message(message: dict) -> tuple[bytes, dict]:
            if fmt != "raw":
                return b"", message
            raw = message.get("raw", "")
            raw = raw if isinstance(raw, str) else raw.decode()
            return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)), message

        def retryable_part_error(exc: Exception) -> bool:
            status = getattr(getattr(exc, "resp", None), "status", None)
            text = str(exc).lower()
            return (status == 429 or (status is not None and status >= 500)
                    or any(reason in text for reason in
                           ("ratelimitexceeded", "userratelimitexceeded", "quotaexceeded")))

        batch_size = _gmail_batch_size() if fmt == "raw" else _gmail_meta_batch_size()
        for offset in range(0, len(message_ids), batch_size):
            chunk = message_ids[offset:offset + batch_size]
            batch_number = offset // batch_size + 1
            batch_total = (len(message_ids) + batch_size - 1) // batch_size
            operation = f"Gmail {side} {fmt} email reads"
            item = (f"batch {batch_number}/{batch_total}; emails "
                    f"{progress_offset + offset + 1}-{progress_offset + offset + len(chunk)} "
                    f"of {progress_total}")

            def receive(request_id, response, exception):
                index = int(request_id)
                if exception is not None:
                    errors[index] = exception
                elif response is None:
                    errors[index] = RuntimeError("Gmail batch response was empty")
                else:
                    try:
                        values[index] = decode_message(response)
                    except Exception as exc:  # noqa: BLE001 - malformed one-item response
                        errors[index] = exc

            self._report_progress(operation, progress_offset + offset, progress_total, item)

            def execute_batch():
                # Keep successes and permanent errors. Rebuild only rejected/unknown parts;
                # outer HTTP failure can happen after some successful callbacks too.
                pending = [i for i in range(offset, offset + len(chunk)) if i not in values
                           and (i not in errors or retryable_part_error(errors[i]))]
                if not pending:
                    return
                budget.acquire(cost * len(pending), _stop_check)
                batch = svc.new_batch_http_request(callback=receive)
                for index in pending:
                    errors.pop(index, None)
                    request = (svc.users().messages().get(userId="me", id=message_ids[index], format="raw") if fmt == "raw"
                               else svc.users().messages().get(userId="me", id=message_ids[index], format="metadata",
                                                               metadataHeaders=list(metadata_headers or RECEIPT_HEADERS)))
                    batch.add(request, request_id=str(index))
                try:
                    batch.execute()
                except Exception as exc:
                    budget.penalise(exc)
                    raise
                transient = next((errors[i] for i in pending
                                  if i in errors and retryable_part_error(errors[i])), None)
                if transient is not None:
                    quota_error = next((errors[i] for i in pending
                                        if i in errors and is_quota_error(errors[i])), None)
                    if quota_error is not None:
                        budget.penalise(quota_error)
                    raise transient
                self._report_progress(operation, progress_offset + offset + len(chunk), progress_total, item)

            try:
                self._x(execute_batch, operation=operation, request_count=lambda: sum(
                    i not in values and (i not in errors or retryable_part_error(errors[i]))
                    for i in range(offset, offset + len(chunk))))
            except Exception as exc:  # noqa: BLE001 - a rejected batch must finish as item errors
                for index in range(offset, offset + len(chunk)):
                    if index not in values:
                        errors.setdefault(index, exc)
            for index in range(offset, offset + len(chunk)):
                if index not in values and index not in errors:
                    errors[index] = RuntimeError("Gmail batch omitted this message response")
                if index in errors:
                    if status_of(errors[index]) == 400:
                        try:
                            # Single-message fallback still passes through quota pacing.
                            values[index] = self._gmail_single(
                                svc, message_ids[index], fmt, budget, cost, metadata_headers)
                            errors.pop(index, None)
                        except Exception as exc:
                            errors[index] = exc
        return values, errors

    def _gmail_raw_chunks(self, pairs, fmt: str = "raw"):
        """Overlap independent tenant reads without sharing discovery HTTP clients.

        AuthManager caches transports per thread. Resolve each service INSIDE its
        worker; never send the main thread's httplib2 transport into the pool.
        At most VERIFY_GMAIL_WINDOW pairs of batches (default 8) are live or held,
        yielded in order; ten bodies per side per batch.
        """
        from concurrent.futures import ThreadPoolExecutor
        size = _gmail_batch_size()
        parallel = os.getenv("VERIFY_GMAIL_PARALLEL_SIDES", "1").lower() not in ("0", "false", "no")
        total = len(pairs)
        def read(side, ids, offset):
            _stop_check()
            svc = (self.auth.source_gmail(self.src_user) if side == "source"
                   else self.auth.target_gmail(self.mail_user))
            return self._raw_many(svc, ids, side, offset, total, fmt=fmt)
        # A bounded read-ahead window of batch pairs, yielded in order. One pair at a
        # time left each mailbox ~10x under Gmail's per-user quota and took 8.7-11.5 h
        # for info@'s 39,756 messages (dharan, 2026-10-23). The window bounds memory too:
        # at most `window` pairs of `size` bodies are held.
        window = _gmail_read_window() if parallel else 1
        import collections
        ahead = collections.deque()

        def submit(offset):
            chunk = pairs[offset:offset + size]
            src_ids, tgt_ids = [p[0] for p in chunk], [p[1] for p in chunk]
            if parallel:
                return offset, chunk, pool.submit(read, "source", src_ids, offset), pool.submit(read, "target", tgt_ids, offset)
            return offset, chunk, None, (read("source", src_ids, offset), read("target", tgt_ids, offset))
        # One executor per mailbox, not per item. It is drained even on stop/error.
        with ThreadPoolExecutor(max_workers=2 * window, thread_name_prefix="verify-mail-read") as pool:
            offsets = iter(range(0, total, size))
            for offset in offsets:
                _stop_check()
                ahead.append(submit(offset))
                if len(ahead) < window:
                    continue
                yield self._settle(ahead.popleft())
            while ahead:
                _stop_check()
                yield self._settle(ahead.popleft())

    @staticmethod
    def _settle(entry):
        offset, chunk, source, target = entry
        if source is None:
            source_result, target_result = target
        else:
            source_result, target_result = source.result(), target.result()
        _stop_check()
        return offset, chunk, source_result, target_result

    @staticmethod
    def _pair_unreadable(index, sid, tid, source_errors, target_errors, res) -> bool:
        """Record why a pair could not be read; True when it is not compared."""
        if index in source_errors:
            exc = source_errors[index]
            if not _gone_from_source(exc, res):
                res["errors"].append(f"message {sid}: could not read the SOURCE: {error_detail(exc)}")
            return True
        if index in target_errors:
            exc = target_errors[index]
            if _is_not_found(exc):
                res["missing"].append({"source": sid, "target": tid,
                                       "why": f"not on the target ({str(exc)[:80]})"})
            else:
                res["errors"].append(f"message {tid}: could not read the TARGET: {error_detail(exc)}")
            return True
        return False

    @staticmethod
    def _mail_state_diffs(sm, tm, sl, tl, date_header) -> list[str]:
        """Labels, read state and date of one message pair -- everything Gmail lets change."""
        diffs = compare_labels({sl.get(i, i) for i in sm.get("labelIds") or []},
                               {tl.get(i, i) for i in tm.get("labelIds") or []})
        if ("UNREAD" in (sm.get("labelIds") or [])) != ("UNREAD" in (tm.get("labelIds") or [])):
            diffs.append("unread state differs")
        try:
            hdr_ms = int(parsedate_to_datetime(date_header).timestamp() * 1000)
        except Exception:      # noqa: BLE001 - no usable Date header
            hdr_ms = None
        ti, si = int(tm.get("internalDate") or 0), int(sm.get("internalDate") or 0)
        if ti and si and ti != si and (hdr_ms is None or abs(ti - hdr_ms) > 1000):
            diffs.append(f"date differs: source {si}, target {ti}, Date header {hdr_ms}")
        return diffs

    def _gmail_history_delta(self, svc, start: str, current: str):
        """Return changed/deleted message IDs and a checkpoint covered by the history pages."""
        if not start.isdigit() or not current.isdigit() or int(current) < int(start):
            raise RuntimeError("Gmail history checkpoint is unavailable or moved backwards")
        if start == current:
            return set(), set(), current
        changed, deleted = set(), set()
        token, seen, records, end_marker = None, set(), 0, None
        known_record_keys = {"id", "messages", "messagesAdded", "messagesDeleted", "labelsAdded", "labelsRemoved"}

        def add_message(container, kind):
            message = container.get("message") or {}
            message_id = message.get("id")
            if not message_id:
                raise RuntimeError(f"Gmail {kind} history event omitted its message identity")
            if kind == "messagesDeleted":
                deleted.add(message_id)
            else:
                changed.add(message_id)

        while True:
            response = self._x(lambda t=token: svc.users().history().list(
                userId="me", startHistoryId=start, maxResults=500, pageToken=t).execute(),
                operation="Gmail inventory history")
            page_marker = str(response.get("historyId") or "")
            if not page_marker.isdigit() or int(page_marker) < int(current):
                raise RuntimeError("Gmail history did not cover the observed mailbox checkpoint")
            end_marker = page_marker
            for record in response.get("history", []) or []:
                records += 1
                if records > 10000:
                    raise RuntimeError("Gmail history window is too large; full inventory required")
                if set(record) - known_record_keys:
                    raise RuntimeError("Gmail history contains an unrecognized change shape")
                for message in record.get("messages", []) or []:
                    add_message({"message": message}, "messages")
                for kind in ("messagesAdded", "messagesDeleted", "labelsAdded", "labelsRemoved"):
                    for change in record.get(kind, []) or []:
                        add_message(change, kind)
                if not any(record.get(k) for k in known_record_keys - {"id"}):
                    raise RuntimeError("Gmail history record has no usable message identities")
            next_token = response.get("nextPageToken")
            if not next_token:
                break
            if next_token in seen:
                raise RuntimeError("Gmail history repeated a page token")
            seen.add(next_token)
            token = next_token
        if not records:
            raise RuntimeError("Gmail history omitted changes before the observed checkpoint")
        # A message can be changed and then deleted in the same window. Its current state is absent.
        changed -= deleted
        return changed, deleted, end_marker

    def _gmail_inventory(self, svc, side: str) -> dict[str, dict]:
        """Read one mailbox inventory, advancing from Gmail history when possible."""
        import verification_inventory as vi

        cache = vi.InventoryCache(self.db, self.src_user, self.tgt_user, "gmail", side)
        profile_marker = None
        try:
            profile = self._x(lambda: svc.users().getProfile(userId="me").execute(),
                               operation=f"Gmail {side} inventory checkpoint")
            value = str(profile.get("historyId") or "")
            profile_marker = value if value.isdigit() else None
        except Exception:
            # The inventory remains verifiable by a full read. Without a checkpoint it is not reusable.
            profile_marker = None

        prior = None
        try:
            prior = cache.load()
        except Exception:
            prior = None

        changed, deleted, marker = set(), set(), profile_marker
        mode, fallback_reason = "full", None
        if prior and profile_marker:
            old_marker, old_items = prior
            try:
                changed, deleted, marker = self._gmail_history_delta(svc, old_marker, profile_marker)
                updated, missed = self._gmail_inventory_metadata(svc, sorted(changed), side)
                deleted.update(missed)
                old_items.update(updated)
                for item_id in deleted:
                    old_items.pop(item_id, None)
                try:
                    cache.apply(marker, updated, deleted)
                except Exception:
                    # The current API read is valid; failure to save only makes the next run do a full read.
                    pass
                mode = "incremental"
                self._inventory_stats = getattr(self, "_inventory_stats", {})
                self._inventory_stats[f"gmail.{side}"] = {
                    "mode": mode, "changed": len(changed), "deleted": len(deleted),
                    "items": len(old_items),
                }
                return old_items
            except Exception as exc:
                fallback_reason = f"history unavailable: {str(exc)[:160]}"

        message_ids = []
        for message in self._list_all(svc, side=side):
            message_id = message.get("id")
            if message_id:
                message_ids.append(message_id)
        items, _missed = self._gmail_inventory_metadata(svc, message_ids, side)
        if profile_marker:
            try:
                cache.replace(profile_marker, items)
            except Exception:
                pass
        stats = {"mode": mode, "changed": len(items), "deleted": 0, "items": len(items)}
        if fallback_reason:
            stats["fallback"] = fallback_reason
        elif not profile_marker:
            stats["fallback"] = "history checkpoint unavailable"
        self._inventory_stats = getattr(self, "_inventory_stats", {})
        self._inventory_stats[f"gmail.{side}"] = stats
        return items

    def _gmail_inventory_metadata(self, svc, message_ids: list[str], side: str):
        """Fetch only requested Gmail metadata, keeping the response window bounded."""
        import verification_inventory as vi

        records, missed = {}, set()
        # Bound retained API responses even when a mailbox is much larger than 40k.
        window = max(10, _gmail_meta_batch_size() * 20)
        for offset in range(0, len(message_ids), window):
            _stop_check()
            chunk = message_ids[offset:offset + window]
            values, errors = self._raw_many(
                svc, chunk, side, progress_offset=offset, progress_total=len(message_ids),
                fmt="metadata", metadata_headers=("Message-ID", "From"),
            )
            for index, message_id in enumerate(chunk):
                if index in errors:
                    if status_of(errors[index]) == 404:
                        missed.add(message_id)
                        continue
                    raise errors[index]
                message = values[index][1]
                record_id = str(message.get("id") or message_id)
                if record_id != message_id:
                    raise RuntimeError(f"Gmail metadata response identity changed for {message_id}")
                records[message_id] = vi.gmail_record(message_id, message)
        return records, missed

    def gmail(self) -> dict:
        res = self._blank()
        src, tgt = self.auth.source_gmail(self.src_user), self.auth.target_gmail(self.mail_user)
        source_inventory = target_inventory = None
        import verification_inventory as vi
        if vi.incremental_enabled():
            try:
                source_inventory = self._gmail_inventory(src, "source")
            except Exception as exc:      # noqa: BLE001 - do not trust a stale source inventory
                res["errors"].append(f"could not establish source mailbox inventory: {error_detail(exc)}")
            try:
                target_inventory = self._gmail_inventory(tgt, "target")
            except Exception as exc:      # noqa: BLE001 - do not trust a stale target inventory
                res["errors"].append(f"could not establish target mailbox inventory: {error_detail(exc)}")
        try:
            sl, tl = self._label_names(src), self._label_names(tgt)
        except Exception as exc:      # noqa: BLE001
            res["errors"].append(f"could not read labels: {error_detail(exc)}")
            sl = tl = {}
        self.seen.names = sorted(sl.items())
        rewritten = {r["item_id"] for r in self.db.conn.execute(
            "SELECT item_id FROM audit_log WHERE source_user=? AND item_type='link_rewrite' AND status='SUCCESS'",
            (self.src_user,))}
        from link_rewrite import rewrite_raw
        mapped_ids, mapped_msgids = {tid for _, tid, _ in self._pairs("message")}, set()
        said: dict[str, int] = {}          # verdict -> how many messages, said once below
        message_pairs = self._pairs("message", sample=True)
        from verification_cache import MailCache
        cache = MailCache(self, src, tgt, (sl, tl))
        self.seen.mail_at = cache.starts.get("source")
        pending = []
        for sid, tid, name in message_pairs:
            cached = cache.get(sid, tid)
            if cached is None:
                pending.append((sid, tid, name))
                continue
            res["checked"] += 1
            res["identical"] += 1
            mapped_msgids.add(cached.get("messageId", ""))
            self.evidence.append({"service":"gmail", "name":cached.get("messageId") or sid,
                "how":("receipted when written; neither copy has changed since its last check (mailbox history)"
                       if cached.get("receipt") else
                       "validated comparison reused after two-tenant history reconciliation"),
                "opened":False, "sha256":(cached.get("sourceSha256") or "")[:16]})
        receipts = self._receipts()
        receipted = [p for p in pending if receipts.get(p[0]) == p[1]]
        pending = [p for p in pending if receipts.get(p[0]) != p[1]]
        self._report_progress("Gmail check receipted emails", 0, len(receipted))
        for offset, chunk, (smeta, serr), (tmeta, terr) in self._gmail_raw_chunks(receipted, fmt="metadata"):
            for index, (sid, tid, _) in enumerate(chunk):
                res["checked"] += 1
                if self._pair_unreadable(index, sid, tid, serr, terr, res):
                    self.seen.was[sid] = (smeta.get(index) or (None, {}))[1].get("historyId")
                    continue
                sm, tm = smeta[index][1], tmeta[index][1]
                head = {h["name"].lower(): h["value"].strip()
                        for h in (sm.get("payload") or {}).get("headers", [])}
                msgid = head.get("message-id", "")
                mapped_msgids.add(msgid)
                diffs = self._mail_state_diffs(sm, tm, sl, tl, head.get("date"))
                self.evidence.append({"service": "gmail", "name": msgid or sid, "opened": False,
                                      "how": "content compared byte for byte when it was copied (receipt); "
                                             "labels, read state and date read now"})
                if diffs:
                    self.seen.was[sid] = sm.get("historyId")
                    res["differences"].append({"item": msgid or sid, "source": sid, "target": tid, "diffs": diffs})
                else:
                    res["identical"] += 1
                    # Content was proven when it was written; labels and read state are what history watches.
                    cache.put(sid, tid, {"messageId": msgid, "receipt": True, "comparison": "receipt"})
            self._report_progress("Gmail check receipted emails", min(offset + len(chunk), len(receipted)),
                                  len(receipted))
        res["receipted"] = len(receipted)
        total_messages = len(pending)
        self._report_progress("Gmail compare mapped emails", 0, total_messages)
        for offset, chunk, source_result, target_result in self._gmail_raw_chunks(pending):
            source_raw, source_errors = source_result
            target_raw, target_errors = target_result
            for index, (sid, tid, _) in enumerate(chunk):
                res["checked"] += 1
                if self._pair_unreadable(index, sid, tid, source_errors, target_errors, res):
                    self.seen.was[sid] = (source_raw.get(index) or (None, {}))[1].get("historyId")
                    continue
                sraw, sm = source_raw[index]
                traw, tm = target_raw[index]
                source_headers = BytesHeaderParser().parsebytes(sraw)
                msgid = (source_headers.get("Message-ID") or "").strip()
                mapped_msgids.add(msgid)
                expected, linked, old_links = None, None, 0
                if sid in rewritten or self.settings.rewrite_drive_links:
                    b64 = base64.urlsafe_b64encode(sraw).decode().rstrip("=")
                    text = mail_text(traw)
                    lookup, linked = copy_lookup(self.db, text), set()
                    # Nobody follows a link in the Trash, and Bitport leaves what was deleted there as it is (lesson 317).
                    binned = "TRASH" in (tm.get("labelIds") or [])

                    def recording(file_id, _lookup=lookup, _seen=linked, _old=text if binned else b""):
                        _seen.add(file_id)      # what this email's expected content depends on (the cache)
                        return None if file_id.encode() in _old else _lookup(file_id)
                    new_b64, n = rewrite_raw(b64, recording)
                    if n or sid in rewritten:
                        expected = base64.urlsafe_b64decode(new_b64 + "=" * (-len(new_b64) % 4))
                    if n and sid not in rewritten and compare_message(sraw, traw)[0] != "different":
                        # Google's import moved it as it was: byte for byte the source, and its links open the old
                        # Workspace's files although each has a copy here (lesson 169).
                        expected, old_links = None, n
                verdict, notes = compare_message(sraw, traw, expected)
                diffs = [f"Drive links still open the old file: {old_links}"] if old_links else []
                if verdict == "different":
                    diffs += [f"message differs: {n}" for n in notes] or ["message differs"]
                diffs += self._mail_state_diffs(sm, tm, sl, tl, source_headers.get("Date"))
                self.evidence.append({"service": "gmail", "name": msgid or sid, "how": verdict, "bytes": len(sraw),
                                      "sha256": sha256(sraw)[:16], "opened": True,
                                      **({"comparisonNotes": notes} if verdict == "equivalent" else {})})
                if verdict in ("identical after rewrite", "equivalent"):
                    said[verdict] = said.get(verdict, 0) + 1
                if diffs:
                    self.seen.was[sid] = sm.get("historyId")
                    res["differences"].append({"item": msgid or sid, "source": sid, "target": tid, "diffs": diffs})
                else:
                    res["identical"] += 1
                    cache.put(sid, tid, {"messageId":msgid, "sourceSha256":sha256(sraw),
                        "targetSha256":sha256(traw), "comparison":verdict}, links=linked)
            completed = min(offset + len(chunk), total_messages)
            self._report_progress("Gmail compare mapped emails", completed, total_messages)
        for verdict, n in said.items():
            res["notes"].append(f"{n} email(s) {verdict}: " + (
                "Drive links repointed at the copies on the target, as intended" if verdict == "identical after rewrite"
                else "the same email, apart from headers Google adds when it inserts one"))
        try:
            mapped_ids |= self._draft_message_ids(tgt)
        except Exception as exc:      # noqa: BLE001 - only the stray check suffers; the drafts are still compared
            res["errors"].append(f"could not list the target's drafts: {error_detail(exc)}")
        self._drafts(src, tgt, res, mapped_ids)
        self._note_sample(res, "message", "draft")
        # Duplicates and extras by Message-ID.
        welcome = 0
        # Second copies Bitport itself put in the target's trash (keep the better copy, 16 Nov 2026), named by
        # their target id in the ledger: Bitport's own retained trash, recoverable 30 days, not a duplicate. So is
        # the old copy a links redo replaced (link_repair; alice, a. -> b., 18 Nov 2026: 6 read as duplicates).
        import re as _re
        bitport_trashed = {m.group(1) for (msg,) in self.db.conn.execute(
            "SELECT error_message FROM audit_log WHERE source_user=? AND ((item_type='dms_duplicate' "
            "AND status='TRASHED') OR (item_type='dms_draft_duplicate' AND status='TRASHED') OR (item_type='link_repair' AND status='SUCCESS'))", (self.src_user,))
            for m in _re.finditer(r"trashed ([\w-]+)", msg or "")}
        kept_trash = 0
        in_the_old = None if source_inventory is None else {r.get("messageId") for r in source_inventory.values()}
        try:
            scanned = 0
            target_messages = (
                (({"id": message_id}, metadata) for message_id, metadata in target_inventory.items())
                if target_inventory is not None else
                ((message, None) for message in self._list_all(tgt))
            )
            target_count = len(target_inventory) if target_inventory is not None else None
            for m, metadata in target_messages:
                scanned += 1
                if (scanned == 1 or scanned % VERIFY_PROGRESS_EVERY == 0
                        or (target_count is not None and scanned == target_count)):
                    self._report_progress("Gmail target inventory", scanned,
                                          total=target_count, item=f"email {m.get('id', '?')}")
                if m["id"] in mapped_ids:
                    continue
                if m["id"] in bitport_trashed:
                    kept_trash += 1
                    continue
                if metadata is not None:
                    head = {"message-id": metadata.get("messageId", ""), "from": metadata.get("from", "")}
                    labels = metadata.get("labels") or []
                else:
                    hdr = self._x(lambda i=m["id"]: tgt.users().messages().get(
                        userId="me", id=i, format="metadata", metadataHeaders=["Message-ID", "From"]).execute())
                    head = {h["name"].lower(): h["value"].strip()
                            for h in hdr.get("payload", {}).get("headers", [])}
                    labels = hdr.get("labelIds") or []
                mid = head.get("message-id", "")
                # A sender domain or Trash label is not an accepted-difference record, with ONE exact
                # exception: Google's own welcome mail, which Google puts in every new target account
                # ("Tips for using your new inbox", "Get the official Gmail app") and which is not the
                # source's data. The tally leaves the same sender out on both sides (tally.NOT_GOOGLE_WELCOME);
                # left in here, every freshly made target user read DIFFERENCES (a. -> b., 17 Nov 2026).
                want = _google_own(head.get("from", "")) if mid and mid not in mapped_msgids else None
                if want:      # a sender that mails other things too: only its one notice is Google's own
                    hdr = self._x(lambda i=m["id"]: tgt.users().messages().get(
                        userId="me", id=i, format="metadata", metadataHeaders=["Subject"]).execute())
                    subject = next((h["value"] for h in hdr.get("payload", {}).get("headers", [])
                                    if h["name"].lower() == "subject"), "")
                    want = None if not subject.strip().startswith(want) else want
                if (want is not None
                        and not self._x(lambda q=mid: src.users().messages().list(
                            userId="me", q=f"rfc822msgid:{q}", includeSpamTrash=True,
                            maxResults=1).execute()).get("messages")):
                    # ...and only when its Message-ID is nowhere on the source: a source welcome mail the
                    # DMS carried over is source data, and stays reported.
                    welcome += 1
                    continue
                # Preserve and report every other unmatched destination for review.
                (res["duplicates"] if mid in mapped_msgids else res["extras"]).append({
                    "target": m["id"], "messageId": mid, "labels": labels,
                    "classification": "UNMATCHED_DESTINATION"})
                if mid and in_the_old is not None and mid not in in_the_old:
                    came = int((hdr if metadata is None else metadata).get("internalDate") or 0) / 1000
                    self.seen.made[m["id"]] = datetime.fromtimestamp(came, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception as exc:      # noqa: BLE001
            res["errors"].append(f"could not list the target's mailbox: {error_detail(exc)}")
        if kept_trash:
            res["notes"].append(f"{kept_trash} second copy(ies) Bitport moved to the target's trash, kept beside the "
                                "mapped copy (recoverable 30 days): not counted")
        if welcome:
            res["notes"].append(f"{welcome} email(s) on the target are Google's own: the new account's welcome mail, "
                                "or a notice about this migration (its Cloud organization, the import's report), "
                                "not the source's data: not counted")
        res["notCopied"] = self._failed(("message", "gmail"))
        self._source_mail_coverage(src, res, source_inventory)
        reference_gaps = self.db.conn.execute(
            "SELECT item_id,error_message FROM audit_log WHERE source_user=? "
            "AND item_type='source_link_reference' AND status='NEEDS_ATTENTION'",
            (self.src_user,)).fetchall()
        if reference_gaps:
            from verification_coverage import check
            res.setdefault("checks", []).append(check(
                "gmail.sourceReferences", "Access to original unavailable Drive references", "NOT_VERIFIED",
                checked=len(reference_gaps), note="Original unavailable URLs were preserved; "
                "restoring their access requires the original file owner. Message equality does not establish link access."))
            res["notes"].append(f"{len(reference_gaps)} source email(s) retain original unavailable Drive references; "
                                "their content is preserved, but referenced-file access remains unverified")
        try:
            cache.finish()
        except Exception as exc:
            res["notes"].append("Receipt cache was not saved; next check will read content again: "+str(exc)[:160])
        res["cache"] = {**cache.stats(),"freshComparisons":len(pending)}
        res["settingsCheck"] = self._gmail_settings(src, tgt)
        return res

    _SETTINGS_CALLS = {
        "labels": lambda u: u.labels().list(userId="me"),
        "sendAs": lambda u: u.settings().sendAs().list(userId="me"), "filters": lambda u: u.settings().filters().list(userId="me"),
        "forwardingAddresses": lambda u: u.settings().forwardingAddresses().list(userId="me"),
        "autoForwarding": lambda u: u.settings().getAutoForwarding(userId="me"),
        "vacation": lambda u: u.settings().getVacation(userId="me"), "language": lambda u: u.settings().getLanguage(userId="me"),
        "imap": lambda u: u.settings().getImap(userId="me"), "pop": lambda u: u.settings().getPop(userId="me"),
        "delegates": lambda u: u.settings().delegates().list(userId="me")}

    def _gmail_settings(self, src, tgt) -> dict:
        """Both mailboxes' carried settings, compared (verification_coverage.gmail_settings_check)."""
        from verification_coverage import gmail_settings_check

        unread: set = set()

        def reader(svc):
            def read(name):
                try:
                    return self._x(lambda: self._SETTINGS_CALLS[name](svc.users()).execute(),
                                   operation=f"Gmail settings: {name}")
                except AttributeError:      # a client without that call (an older library, a fake)
                    unread.add(name)
                except Exception:      # noqa: BLE001 - one refused setting (a scope not granted) is named, not fatal
                    unread.add(name)
                return None
            return read
        return gmail_settings_check(reader(src), reader(tgt), unread, self._translate)

    def _source_mail_coverage(self, src, res, inventory=None):
        """A matched mapping is not proof that every source message was mapped."""
        known = {sid for sid, _, _ in self._pairs("message")}
        known_drafts = {sid for sid, _, _ in self._pairs("draft")}
        existing = {(i.get("type"), i.get("id")) for i in res["notCopied"]}
        try:
            draft_messages, token, seen = set(), None, set()
            while True:
                response = self._x(lambda t=token: src.users().drafts().list(
                    userId="me", maxResults=100, pageToken=t, includeSpamTrash=True).execute(),
                    operation="Gmail source draft coverage")
                for draft in response.get("drafts", []):
                    mid = (draft.get("message") or {}).get("id")
                    if mid:
                        draft_messages.add(mid)
                    did = draft.get("id")
                    if did and did not in known_drafts and ("draft", did) not in existing:
                        res["notCopied"].append({"type": "draft", "id": did,
                            "status": "UNMAPPED_SOURCE", "error": "Live source draft has no migration mapping"})
                        existing.add(("draft", did))
                token = response.get("nextPageToken")
                if not token:
                    break
                if token in seen:
                    raise RuntimeError("source draft inventory repeated a page token")
                seen.add(token)
            deliberately_skipped = {r[0] for r in self.db.conn.execute(
                "SELECT item_id FROM audit_log WHERE source_user=? AND item_type='message' AND status='SKIPPED_CHAT'",
                (self.src_user,))}
            # Mail without a Drive link is handed to Google's DMS, not missing: the ledger records it
            # as DEFERRED_TO_DMS. Live (info@/audit@, 5 Nov 2026) 822 of them read as "no mapping".
            from config import DEFERRED_TO_DMS, owed_to_dms
            deferred = {r[0] for r in self.db.conn.execute(
                "SELECT item_id FROM audit_log WHERE source_user=? AND item_type='message' AND status=?",
                (self.src_user, DEFERRED_TO_DMS))}
            # Link mail left to the DMS by the operator's choice (config.DMS_OWED_FAILURES) is owed too.
            deferred |= {r[0] for r in self.db.conn.execute(
                "SELECT item_id, error_message FROM audit_log WHERE source_user=? AND item_type='message' "
                "AND status LIKE 'FAILED%'", (self.src_user,)) if owed_to_dms("message", r[1])}
            owed = 0
            scanned = 0
            messages = (({"id": message_id} for message_id in inventory)
                        if inventory is not None else self._list_all(src, side="source"))
            for message in messages:
                scanned += 1
                sid = message.get("id")
                if sid and sid in deferred and sid not in known:
                    owed += 1
                    continue
                if sid and sid not in known and sid not in draft_messages and sid not in deliberately_skipped and ("message", sid) not in existing:
                    res["notCopied"].append({"type": "message", "id": sid,
                        "status": "UNMAPPED_SOURCE", "error": "Live source message has no migration mapping; destination coverage is not established"})
                    existing.add(("message", sid))
            res["notes"].append(f"Source coverage: inventoried {scanned} live email IDs, including spam and trash; checked unmapped emails and drafts")
            if not scanned and not draft_messages:
                # Nothing to copy is a complete answer, not an unmade check (a. -> b., 8 Dec 2026: 15 mailboxes
                # empty on the source read INCOMPLETE). Strays on the target are still judged as extras.
                res["emptySource"] = True
            if owed:
                res["notes"].append(f"{owed} email(s) without a Drive link are owed to Google's DMS, not missing")
            if deliberately_skipped:
                res["notes"].append(f"{len(deliberately_skipped)} legacy chat message(s) are outside Gmail migration coverage")
            # Every live source message was listed, sampled check or not: an unmapped message this
            # listing no longer names is copied or gone (verification_repairs.enqueue_findings).
            res["sourceCoverage"] = True
        except Exception as exc:
            res["errors"].append(f"could not establish full source mailbox coverage: {str(exc)[:160]}")

    def _draft_message_ids(self, svc) -> set[str]:
        """The message behind every draft in the mailbox: messages.list returns a draft's message
        among the rest, and it is not a stray."""
        out, token, seen_tokens, page = set(), None, set(), 0
        while True:
            page += 1
            operation = "Gmail draft inventory"
            self._report_progress(operation, len(out), item=f"page {page}")
            r = self._x(lambda t=token: svc.users().drafts().list(
                userId="me", maxResults=500, pageToken=t).execute(), operation=operation)
            out |= {(d.get("message") or {}).get("id") for d in r.get("drafts", [])}
            next_token = r.get("nextPageToken")
            if not next_token:
                return out - {None}
            if next_token in seen_tokens:
                raise RuntimeError(f"Gmail draft inventory repeated a page token after page {page}")
            seen_tokens.add(next_token)
            token = next_token

    def _draft_raw(self, svc, did) -> tuple[bytes, str, str | None]:
        d = self._x(lambda: svc.users().drafts().get(userId="me", id=did, format="raw").execute())
        m = d.get("message") or {}
        raw = m.get("raw", "")
        raw = raw if isinstance(raw, str) else raw.decode()
        return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)), m.get("id", ""), m.get("historyId")

    def _drafts(self, src, tgt, res, mapped_ids) -> None:
        """Drafts are copied by a pass of their own, so they are opened and compared like messages.
        Their underlying message ids are recorded so a draft is never mistaken for a stray."""
        pairs = self._pairs("draft", sample=True)
        self._report_progress("Gmail compare drafts", 0, len(pairs))
        for pair_index, (sid, tid, _) in enumerate(pairs):
            self._report_progress("Gmail compare drafts", pair_index, len(pairs), f"draft {sid}")
            res["checked"] += 1
            try:
                sraw, _m, self.seen.was[sid] = self._draft_raw(src, sid)
            except Exception as exc:      # noqa: BLE001
                if _gone_from_source(exc, res):
                    continue
                res["errors"].append(f"draft {sid}: could not read the SOURCE: {error_detail(exc)}")
                continue
            try:
                traw, tmsg, _h = self._draft_raw(tgt, tid)
            except Exception as exc:      # noqa: BLE001
                if _is_not_found(exc):
                    res["missing"].append({"source": sid, "target": tid,
                                           "why": f"draft not on the target ({str(exc)[:80]})"})
                else:
                    res["errors"].append(f"draft {tid}: could not read the TARGET: {error_detail(exc)}")
                continue
            mapped_ids.add(tmsg)
            verdict, notes = compare_draft(sraw, traw, self._translate)
            self.evidence.append({"service": "gmail", "name": f"draft {sid}", "how": verdict, "bytes": len(sraw),
                                  "sha256": sha256(sraw)[:16], "opened": True})
            if verdict == "different":
                res["differences"].append({"item": f"draft {sid}", "source": sid, "target": tid,
                                           "diffs": [f"draft differs: {n}" for n in notes]})
            else:
                res["identical"] += 1
        self._report_progress("Gmail compare drafts", len(pairs), len(pairs))
        if self._pairs("draft"):
            res["notes"].append("drafts: Gmail rebuilds a draft's Message-Id, Date and From when it is created, so drafts "
                                "are compared on recipients, subject and body, not byte for byte")

    def _list_all(self, svc, side="target") -> Iterator[dict]:
        """Stream target message IDs so a large mailbox does not accumulate in memory.

        The previous implementation built a list of every target message, called the API
        outside the retry/progress wrapper, and trusted every nextPageToken forever. A large
        tenant could therefore appear frozen for hours or loop forever on a repeated token.
        """
        token, seen_tokens, page, total = None, set(), 0, 0
        while True:
            page += 1
            operation = f"Gmail {side} inventory"
            self._report_progress(operation, total, item=f"page {page}")
            window_q = __import__("scope_filter").gmail_query("", __import__("scope_filter").load(self.db.conn))
            r = self._x(lambda t=token: svc.users().messages().list(
                userId="me", maxResults=500, pageToken=t, includeSpamTrash=True,
                **({"q": window_q} if window_q else {})).execute(),
                operation=operation)
            messages = r.get("messages", [])
            total += len(messages)
            for message in messages:
                yield message
            next_token = r.get("nextPageToken")
            if not next_token:
                self._report_progress(operation, total, item=f"complete after {page} page(s)")
                return
            if next_token in seen_tokens:
                raise RuntimeError(f"Gmail {side} inventory repeated a page token after page {page}; "
                                   f"stopped after {total} message IDs")
            seen_tokens.add(next_token)
            token = next_token

    # -- Calendar ---------------------------------------------------------
    def calendar(self) -> dict:
        res = self._blank()
        src, tgt = self.auth.source_calendar(self.src_user), self.auth.target_calendar(self.tgt_user)
        cal_map = {s: t for s, t, _ in self._pairs("calendar")}
        ev_notes: list[str] = []
        pairs = self._pairs("event", sample=True)
        self._report_progress("Calendar compare events", 0, len(pairs))
        for pair_index, (key, tid, _) in enumerate(pairs):
            self._report_progress("Calendar compare events", pair_index, len(pairs), f"event {tid}")
            res["checked"] += 1
            src_cal, _, eid = key.partition("::")
            tgt_cal = cal_map.get(src_cal) or "primary"
            try:
                sev = self._x(lambda: src.events().get(calendarId=src_cal or "primary", eventId=eid).execute())
            except Exception as exc:      # noqa: BLE001
                if _gone_from_source(exc, res):
                    continue
                res["errors"].append(f"event {eid}: could not read the SOURCE: {error_detail(exc)}")
                continue
            self.seen.was[eid] = max(sev.get("updated") or "9999", self.seen.was.get(eid, ""))      # one id on every calendar
            try:
                tev = self._x(lambda: tgt.events().get(calendarId=tgt_cal, eventId=tid).execute())
            except Exception as exc:      # noqa: BLE001
                if _is_not_found(exc):
                    res["missing"].append({"source": eid, "target": tid, "name": sev.get("summary"),
                                           "why": f"not on the target ({str(exc)[:80]})"})
                else:
                    res["errors"].append(f"event {tid}: could not read the TARGET: {error_detail(exc)}")
                continue
            diffs = compare_event(sev, tev, self._translate, copy_lookup(self.db, json.dumps(tev).encode()), ev_notes,
                                  links=self.settings.rewrite_drive_links)
            self.evidence.append({"service": "calendar", "name": sev.get("summary"), "opened": True, "how": "fields compared"})
            if diffs:
                res["differences"].append({"item": sev.get("summary"), "source": eid, "target": tid, "diffs": diffs})
            else:
                res["identical"] += 1
        self._report_progress("Calendar compare events", len(pairs), len(pairs))
        for text in sorted(set(ev_notes)):
            res["notes"].append(f"{ev_notes.count(text)} time(s), {text}")
        self._note_sample(res, "event")
        res["notCopied"] = self._failed(("event", "calendar"))
        # Nothing recorded and nothing failed: read the source's own calendars. None holding
        # an event is 1:1 with nothing to copy, not unchecked (live, dharan.gov.np pilot:
        # three users with no events of their own read "incomplete 0/0").
        if res["checked"] == 0 and not res["errors"] and not res["notCopied"]:
            try:
                import inventory
                n = inventory.scan_calendar(src)
                # At least the primary must have been read: no calendar at all is not
                # evidence of an empty one.
                if n.get("calendars") and not n.get("events"):
                    res["emptySource"] = True
                    res["notes"].append(f"the source's {n.get('calendars', 0)} own calendar(s) hold no events"
                                        + (f"; {n['followed']} followed calendar(s) are re-followed, not copied"
                                           if n.get("followed") else ""))
            except Exception as exc:      # noqa: BLE001 - unread stays INCOMPLETE
                res["errors"].append(f"the source's calendars could not be read: {error_detail(exc)}")
        return res

    def directory(self):
        import verification_coverage
        res = verification_coverage.directory(self)
        res["notCopied"] += self._failed(("directory",))
        return res

    def chat(self):
        import verification_coverage
        res = verification_coverage.chat(self)
        res["notCopied"] += self._failed(("chat",))      # the whole service failed for this user
        return res

    # -- Contacts ---------------------------------------------------------
    def contacts(self) -> dict:
        res = self._blank()
        src, tgt = self.auth.source_people(self.src_user), self.auth.target_people(self.tgt_user)
        pairs = self._pairs("contact", sample=True)
        all_pairs = self._pairs("contact")
        mapped_source_ids = {sid for sid, _, _ in all_pairs}
        skipped_source_ids = {r["item_id"] for r in self.db.conn.execute(
            "SELECT item_id FROM audit_log WHERE source_user=? AND item_type='contact' "
            "AND status='SKIPPED_EMPTY'", (self.src_user,))}
        source_ids = self._contact_source_ids(src)
        if source_ids is None:
            res["errors"].append(getattr(self, "_contact_inventory_error",
                                         "could not inventory source contacts"))
        else:
            unmapped = sorted(source_ids - mapped_source_ids - skipped_source_ids)
            if unmapped:
                res["unmappedSource"] = len(unmapped)
                res["errors"].append(
                    f"{len(unmapped)} source contact(s) have no ledger mapping; "
                    "the target cannot be matched safely"
                    + (f" (examples: {', '.join(unmapped[:5])})" if unmapped else ""))
            elif not (source_ids - skipped_source_ids):
                res["emptySource"] = True
                if skipped_source_ids:
                    res["notes"].append(
                        f"the source has no mappable contacts; {len(source_ids & skipped_source_ids)} empty contact stub(s) were skipped")
                else:
                    res["notes"].append("the source has no remaining contacts to compare")
        labels, names = self._contact_labels(src, tgt, res)
        self._report_progress("Contacts read source", 0, len(pairs))
        source_people, source_errors = self._people_batch(src, [sid for sid, _, _ in pairs], "source")
        self._report_progress("Contacts read target", 0, len(pairs))
        target_people, target_errors = self._people_batch(tgt, [tid for _, tid, _ in pairs], "target")
        for sid, tid, _ in pairs:
            res["checked"] += 1
            if sid in source_errors:
                code, message = source_errors[sid]
                if code == 5:  # google.rpc.Code.NOT_FOUND: deleted on source after migration
                    res["checked"] -= 1
                    res["goneFromSource"] = res.get("goneFromSource", 0) + 1
                    continue
                res["errors"].append(f"contact {sid}: could not read the SOURCE: {message[:100]}")
                continue
            if tid in target_errors:
                code, message = target_errors[tid]
                if code == 5:
                    self._seen_contact(sid, source_people.get(sid))
                    res["missing"].append({"source": sid, "target": tid,
                                           "why": f"not on the target ({message[:80]})"})
                else:
                    res["errors"].append(f"contact {tid}: could not read the TARGET: {message[:100]}")
                continue
            sp, tp = source_people.get(sid), target_people.get(tid)
            self._seen_contact(sid, sp)
            if sp is None or tp is None:
                res["errors"].append(f"contact {sid}: People API batch response omitted a requested person")
                continue
            name = ((sp.get("names") or [{}])[0]).get("displayName") or sid
            # As written: contacts_engine copies a contact's addresses exactly, so a
            # colleague's old address stays old (live, dharan.gov.np pilot: the check
            # translated them and called 20 exact copies different).
            diffs = compare_contact(sp, tp, lambda v: v)
            want, have = {labels[g] for g in _groups_of(sp) if g in labels}, _groups_of(tp) & set(labels.values())
            diffs += [f"labels {what} the target: {sorted(names[g] for g in which)}"
                      for what, which in (("missing on", want - have), ("added on", have - want)) if which]
            self.evidence.append({"service": "contacts", "name": name, "opened": True, "how": "fields compared"})
            if diffs:
                res["differences"].append({"item": name, "source": sid, "target": tid, "diffs": diffs})
            else:
                res["identical"] += 1
        self._report_progress("Contacts compare people", len(pairs), len(pairs))
        res["duplicates"] = self._contact_duplicates(tgt, {tid for _, tid, _ in all_pairs}, res)
        self._note_sample(res, "contact")
        res["notCopied"] = self._failed(("contact", "contacts"))
        return res

    def _seen_contact(self, sid, person) -> None:
        """For set_apart: when the old contact last changed, and the labels on it, which move no time of its own."""
        if person:
            self.seen.was[sid] = _update_time(person) or "9999"
            if on_it := sorted(_groups_of(person) - {"contactGroups/myContacts"}):
                self.seen.looks[sid] = on_it

    def _contact_labels(self, src, tgt, res: dict) -> tuple[dict, dict]:
        """({old label: its copy}, {copy: its name}), the star among them; a label with no copy, or with another name, is
        a difference of its own. Until lesson 265 a contact without its labels or its star read as identical."""
        try:
            here, there = (self._own_labels(svc) for svc in (src, tgt))
        except Exception as exc:      # noqa: BLE001 - unread is INCOMPLETE, never "nothing missed"
            res["errors"].append(f"the contact labels could not be read: {error_detail(exc)}")
            return {}, {}
        self.seen.looks.update(here)
        copies = {s: t for s, t, _ in self._pairs("contact_group")}
        for g, name in sorted(here.items()):
            name, t = name or "Imported group", copies.get(g)
            why = "has no copy" if t not in there else f"name: {name!r} -> {there[t]!r}" if there[t] != name else ""
            if why:
                res["differences"].append({"item": name, "source": g, "target": t, "scope": "label", "diffs": [f"contact label {why}"]})
        return ({STARRED: STARRED, **{g: copies[g] for g in here if copies.get(g) in there}}, {STARRED: "starred", **there})

    def _own_labels(self, svc) -> dict[str, str]:
        """The labels a person made for their contacts: {resource name: name}."""
        out, token = {}, None
        while True:
            r = self._x(lambda t=token: svc.contactGroups().list(pageSize=200, pageToken=t).execute(), operation="Contacts labels")
            out.update({g["resourceName"]: g.get("name") or "" for g in r.get("contactGroups", [])
                        if g.get("groupType") == "USER_CONTACT_GROUP"})
            token = r.get("nextPageToken")
            if not token:
                return out

    def _contact_duplicates(self, svc, mapped_targets: set, res: dict) -> list:
        """An unmapped target contact named like a mapped one is a second copy (t16, 27 Nov 2026: a copy older
        than the ledger's outlived the reset and the run added another; the check read IDENTICAL). One with a
        name of its own may be the user's own new contact, and is left alone."""
        people, token = {}, None
        try:
            while True:
                r = self._x(lambda t=token: svc.people().connections().list(
                    resourceName="people/me", pageSize=1000, pageToken=t, personFields="names").execute(),
                    operation="Contacts target inventory")
                for p in r.get("connections", []):
                    people[p["resourceName"]] = ((p.get("names") or [{}])[0].get("displayName") or "").strip()
                token = r.get("nextPageToken")
                if not token:
                    break
        except Exception as exc:      # noqa: BLE001 - a failed read is said, never read as "no duplicates"
            res["errors"].append(f"could not inventory target contacts: {error_detail(exc)}")
            return []
        named = {people[t] for t in mapped_targets if people.get(t)}
        return [{"item": name, "target": rn, "error": "a second copy of a migrated contact (not in the ledger)"}
                for rn, name in sorted(people.items()) if rn not in mapped_targets and name and name in named]

    def _contact_source_ids(self, svc) -> set[str] | None:
        """Inventory source contact resource names to confirm empty sources and
        expose source contacts that have no ledger mapping.

        People API permits 1,000 people per page. This is an ID-only read; the
        expensive field comparison remains batched and limited by the verifier
        sample setting.
        """
        ids: set[str] = set()
        token = None
        page = 0
        try:
            while True:
                page += 1
                self._report_progress("Contacts source inventory", len(ids), item=f"page {page}")
                response = self._x(lambda t=token: svc.people().connections().list(
                    resourceName="people/me", pageSize=1000, pageToken=t,
                    personFields="metadata").execute(), operation="Contacts source inventory")
                ids.update(p["resourceName"] for p in response.get("connections", [])
                           if p.get("resourceName"))
                token = response.get("nextPageToken")
                if not token:
                    self._report_progress("Contacts source inventory", len(ids), len(ids))
                    return ids
        except Exception as exc:      # noqa: BLE001 - API failure must not look like an empty source
            self._report_progress("Contacts source inventory", len(ids), item="inventory failed")
            # Let the caller distinguish the failed inventory from a genuinely empty set.
            res_error = f"could not inventory source contacts: {error_detail(exc)}"
            self._contact_inventory_error = res_error
            return None

    def _people_batch(self, svc, resource_names: list[str], side: str = "tenant") -> tuple[dict[str, dict], dict[str, tuple[int | None, str]]]:
        """Fetch contact details in bounded People API batches.

        The former one-get-per-contact loop made two round trips for every
        migrated contact. A batch of up to 200 preserves per-person failures
        while reducing that to one round trip per 200 contacts per tenant.
        """
        people: dict[str, dict] = {}
        errors: dict[str, tuple[int | None, str]] = {}
        batch_total = (len(resource_names) + PEOPLE_BATCH_SIZE - 1) // PEOPLE_BATCH_SIZE
        for start in range(0, len(resource_names), PEOPLE_BATCH_SIZE):
            batch = resource_names[start:start + PEOPLE_BATCH_SIZE]
            batch_number = start // PEOPLE_BATCH_SIZE + 1
            operation = f"Contacts read {side}"
            self._report_progress(operation, start, len(resource_names), f"batch {batch_number}/{batch_total}")
            response = self._x(lambda names=batch: svc.people().getBatchGet(
                resourceNames=names, personFields=PERSON_FIELDS).execute(), operation=operation)
            entries = response.get("responses", [])
            for index, entry in enumerate(entries):
                person = entry.get("person") or {}
                fallback = batch[index] if index < len(batch) else None
                name = (entry.get("requestedResourceName")
                        or person.get("resourceName") or fallback)
                if name not in batch:
                    continue
                if person:
                    people[name] = person
                    continue
                status = entry.get("status") or {}
                try:
                    code = int(status.get("code")) if status.get("code") is not None else None
                except (TypeError, ValueError):
                    code = None
                errors[name] = (code, str(status.get("message") or "no person returned"))
            for name in batch:
                if name not in people and name not in errors:
                    errors[name] = (None, "People API batch response omitted this person")
        self._report_progress(f"Contacts read {side}", len(resource_names), len(resource_names))
        return people, errors

    # -- Tasks ------------------------------------------------------------
    def _tasks_of(self, svc, list_id) -> dict:
        out, token, seen_tokens, page = {}, None, set(), 0
        while True:
            page += 1
            operation = "Tasks pagination"
            self._report_progress(operation, len(out), item=f"list {list_id}, page {page}")
            r = self._x(lambda t=token: svc.tasks().list(
                tasklist=list_id, maxResults=100, pageToken=t, showCompleted=True, showHidden=True, showAssigned=True).execute(),
                operation=operation)
            for t in r.get("items", []):
                out[t["id"]] = t
            next_token = r.get("nextPageToken")
            if not next_token:
                return out
            if next_token in seen_tokens:
                raise RuntimeError(f"Tasks list {list_id} repeated a page token after page {page}")
            seen_tokens.add(next_token)
            token = next_token

    def _list_names(self, svc) -> dict[str, str]:
        out, token = {}, None
        while True:
            page = self._x(lambda t=token: svc.tasklists().list(maxResults=100, pageToken=t).execute(), operation="Tasks lists")
            out.update({tl["id"]: tl.get("title") or "" for tl in page.get("items", [])})
            token = page.get("nextPageToken")
            if not token:
                return out

    def _all_tasks(self, svc) -> dict:
        """{task: (its list, the task)} over every list of an account."""
        return {i: (tl, t) for tl in self._list_names(svc) for i, t in self._tasks_of(svc, tl).items()}

    def tasks(self) -> dict:
        res = self._blank()
        src, tgt = self.auth.source_tasks(self.src_user), self.auth.target_tasks(self.tgt_user)
        task_map = {s: t for s, t, _ in self._pairs("task")}
        keep = {s for s, _, _ in self._pairs("task", sample=True)}
        lists = seen = 0
        elsewhere = None
        task_lists = self._pairs("task_list")
        decided = {r[0] for r in self.db.conn.execute(
            "SELECT item_id FROM audit_log WHERE source_user=? AND item_type IN ('task','task_list') "
            "AND status LIKE 'SKIPPED%'", (self.src_user,))}
        here: dict[str, str] = {}
        there: dict[str, str] = {}
        known = False
        try:
            here, there = self._list_names(src), self._list_names(tgt)
            known = True
        except Exception as exc:      # noqa: BLE001 - unread is INCOMPLETE, never "nothing missed"
            res["errors"].append(f"the task lists could not be read: {error_detail(exc)}")
        res["notCopied"] += [{"type": "task_list", "id": i, "status": "UNMAPPED_SOURCE",
                              "error": f"Live source task list {name!r} has no migration mapping"}
                             for i, name in here.items() if i not in {s for s, _, _ in task_lists} | decided]
        self._report_progress("Tasks read lists", 0, len(task_lists))
        for list_index, (slist, tlist, title) in enumerate(task_lists):
            self._report_progress("Tasks read lists", list_index, len(task_lists), title)
            sts = None
            try:
                sts = self._tasks_of(src, slist)
                tts = self._tasks_of(tgt, tlist)
            except Exception as exc:      # noqa: BLE001
                if known and slist not in here:      # deleted in the old account since: until lesson 327 never finished for it
                    res["goneFromSource"] = res.get("goneFromSource", 0) + 1
                    continue
                res["errors"].append(f"task list {title!r}: {error_detail(exc)}")
                if known and tlist not in there:
                    self.seen.lists_gone.append({"source": slist, "target": tlist, "name": title, "error": res["errors"][-1]})
                    if sts is not None:      # looked at, as a file whose copy is gone
                        lists, seen, res["checked"] = lists + 1, seen + len(sts), res["checked"] + len(sts.keys() & keep & task_map.keys())
                continue
            self.seen.looks[slist] = [here.get(slist), [[t["id"], t.get("parent")] for t in
                                                        sorted(sts.values(), key=lambda t: t.get("position") or "")]]
            lists += 1
            seen += len(sts)
            name = here.get(slist) or "Imported list"
            diffs = [f"list name: {name!r} -> {there[tlist]!r}"] if slist in here and there.get(tlist, name) != name else []
            if any(want != have for want, have in orders(sts.values(), task_map, tts)):      # lists arrived upside down, and this check read IDENTICAL (236)
                diffs.append("its tasks are in another order")
            if diffs:
                res["differences"].append({"item": title, "source": slist, "target": tlist, "scope": "list", "diffs": diffs})
            # An unmapped target task titled like a mapped one in the same list is a second copy (F-kill, 27 Nov
            # 2026: tasks.created@2 left 21 on b. for 20 and this check read IDENTICAL). One with a title of its
            # own may be the user's own new task, and is left alone.
            mapped = set(task_map.values())
            named = {tts[t].get("title") for t in mapped if t in tts and tts[t].get("title")}
            res["duplicates"] += [{"item": tt.get("title"), "target": tid, "error": "a second copy of a migrated task (not in the ledger)"}
                                  for tid, tt in sorted(tts.items()) if tid not in mapped and tt.get("title") in named]
            for sid, st in sorted(sts.items(), key=lambda row: bool(row[1].get("parent"))):      # repaired in this order too: a task goes back before those under it
                tid = task_map.get(sid)
                if not tid:
                    # Read as "not in the sample" before: a task the copy missed was named by nothing (lesson 167).
                    if sid not in decided:
                        res["notCopied"].append({"type": "task", "id": sid, "status": "UNMAPPED_SOURCE",
                                                 "error": f"Live source task in {title!r} has no migration mapping"})
                    continue
                if sid not in keep:
                    continue            # not in the sample
                res["checked"] += 1
                self.seen.was[sid], self.seen.looks[sid] = st.get("updated") or "9999", [slist, st.get("parent")]
                at, tt = tlist, tts.get(tid)
                if tt is None:
                    elsewhere = self._all_tasks(tgt) if elsewhere is None else elsewhere
                    at, tt = elsewhere.get(tid, (None, None))
                if tt is None:
                    res["missing"].append({"source": sid, "target": tid, "name": st.get("title"), "why": "not on the target"})
                    continue
                diffs = (compare_task(st, tt, self.db if self.settings.rewrite_drive_links else None)
                         + ([f"in another list than {title!r}"] if at != tlist else []))
                sp, tp = st.get("parent"), tt.get("parent")
                if bool(sp) != bool(tp) or (sp and task_map.get(sp) != tp):
                    diffs.append("parent task differs")
                self.evidence.append({"service": "tasks", "name": st.get("title"), "opened": True, "how": "fields compared"})
                if diffs:
                    if opens_old((tt.get("title"), tt.get("notes")), copy_lookup(self.db, json.dumps(tt).encode())):
                        self.seen.owed.add(sid)
                    res["differences"].append({"item": st.get("title"), "source": sid, "target": tid, "diffs": diffs, "list": at})
                else:
                    res["identical"] += 1
        self._report_progress("Tasks read lists", len(task_lists), len(task_lists))
        self._report_progress("Tasks compare tasks", res["checked"], len(keep))
        self._note_sample(res, "task")
        found = {i["id"] for i in res["notCopied"]}
        res["notCopied"] += [i for i in self._failed(("task", "task_list", "tasks")) if i.get("id") not in found]
        # Every list read and none held a task: nothing to copy is 1:1, not unchecked.
        if lists and not seen and not set(res["errors"]) - {i["error"] for i in self.seen.lists_gone}:
            res["emptySource"] = True
            res["notes"].append(f"the source's {lists} task list(s) hold no tasks")
        return res


# ---------------------------------------------------------------------------
# A run
# ---------------------------------------------------------------------------
def _verdict_by_user(users: dict, expected: dict, services) -> tuple[str, list[str]]:
    """verdict_of over each user's OWN services; the worst wins (DIFFERENCES, then INCOMPLETE)."""
    verdicts, reasons = [], []
    for u, per in users.items():
        v, r = verdict_of({u: per}, expected.get(u, services))
        verdicts.append(v)
        reasons += r
    for worst in ("DIFFERENCES", "INCOMPLETE"):
        if worst in verdicts:
            return worst, reasons
    return (verdicts[0] if verdicts else verdict_of({}, services)[0]), reasons


def verdict_of(users: dict, services: tuple[str, ...]) -> tuple[str, list[str]]:
    """IDENTICAL only when every paired item matched and nothing was left over.
    A check that could not be made is INCOMPLETE, never a pass."""
    reasons, incomplete, bad = [], False, False
    for user, per in users.items():
        for svc in services:
            r = per.get(svc)
            if r is None:
                incomplete = True
                reasons.append(f"{user}: {svc} was not checked")
                continue
            if r.get("coverageComplete") is False:
                incomplete = True
                reasons.append(f"{user}: {svc} has required scopes that are not fully checked")
            if r.get("unverified"):
                incomplete = True
                states = sorted({u.get("state", "UNVERIFIED") for u in r["unverified"]})
                reasons.append(f"{user}: {svc} has {len(r['unverified'])} object(s) not verified "
                               f"({', '.join(states)}) -- not identical, not different: unread")
            if r["errors"]:
                incomplete = True
                reasons.append(f"{user}: {svc} had {len(r['errors'])} check(s) that could not be made")
            elif r["checked"] == 0 and not r.get("emptySource"):
                incomplete = True
                reasons.append(f"{user}: {svc} checked no items and the source was not confirmed empty")
            for label in ("differences", "missing", "duplicates", "notCopied", "extras"):
                if r[label]:
                    bad = True
                    reasons.append(f"{user}: {svc} has {len(r[label])} {label}")
    if bad:
        return "DIFFERENCES", reasons
    if incomplete:
        return "INCOMPLETE", reasons
    return "IDENTICAL", reasons


def service_complete(result: dict) -> bool:
    """A service is complete only when every requested read returned a usable result.

    Known differences are complete checks. An error, or zero checks without an explicitly
    verified empty source, is incomplete and must not be presented as a pass.
    """
    return (not result.get("errors") and not result.get("unverified")
            and result.get("coverageComplete") is not False
            and (result.get("checked", 0) > 0 or result.get("emptySource", False)))


def chat_in_scope(db, settings, user: str) -> bool:
    """Is Chat part of this user's migration: selected for the run, mapped, or really attempted (a refusal is
    not an attempt -- _chat_attempted). A Chat that failed outright is in scope and still reads as not copied."""
    selected = getattr(settings, "migrate_chat", None)
    if selected is None:
        import config
        selected = config.chat_by_default()
    if selected:
        return True
    if db.conn.execute("SELECT 1 FROM id_mapping WHERE source_user=? AND type='chat_space' LIMIT 1",
                       (user,)).fetchone():
        return True
    return _chat_attempted(db, user)


def retire_chat(db, users) -> None:
    """Retire Chat findings of users for whom Chat is not part of the migration: their saved Chat verdict and
    their open Chat queue rows. Nothing about it is owed, so nothing about it is left open."""
    if not users or not hasattr(db, "write"):
        return
    import verification_repairs
    verification_repairs.ensure(db)
    from db import utc_now
    with db.write() as conn:
        for u in users:
            conn.execute("DELETE FROM user_verification WHERE source_user=? AND service='chat'", (u,))
            rows = conn.execute("SELECT source_user,service,finding_key,item_id,issue FROM verification_repair_queue "
                                "WHERE source_user=? AND service='chat' AND state NOT IN ('RESOLVED','OUT_OF_SCOPE')", (u,)).fetchall()
            verification_repairs._resolve(conn, rows, utc_now())


def _chat_attempted(db, user: str) -> bool:
    """A Chat row that is a REFUSAL (no access to the service: a skipped row, or a 403 PERMISSION_DENIED)
    is not an attempt to copy: education@ spent 3 minutes and 9 retries verifying Chat against a scope
    nobody granted, and ended INCOMPLETE (live, 7 Nov 2026). A real failure still reads as not copied."""
    from main import _service_unreachable
    for r in db.conn.execute("SELECT status, error_message FROM audit_log WHERE source_user=? AND item_type IN "
                             "('chat','chat_space','chat_message')", (user,)):
        if not (r["status"] or "").startswith("SKIPPED") and not _service_unreachable(r["error_message"] or ""):
            return True
    return False


def repair_after_user_pending_deploy() -> bool:
    """True only for the repair backlog (the flag it honours is VERIFY_YIELD_TO_DEPLOY=1, set by the
    dispatcher); a person's One-to-one run is never cut short by a deploy flag."""
    if os.getenv("VERIFY_YIELD_TO_DEPLOY", "") != "1":
        return False
    import verification_repairs
    return verification_repairs.deploy_pending()


def run(auth, db, settings, users: list[str] | None = None, services=ALL_SERVICES, retry=lambda f: f,
        progress=print, limit: int | None = None, on_user=None, on_service=None, services_for=None) -> dict:
    ident = {r["source_email"]: r["target_email"] for r in db.all_identities() if r["entity_type"] == "user"}
    chosen = [u for u in (users or list(ident)) if u in ident]
    services = tuple(s for s in ALL_SERVICES if s in services)
    if getattr(settings, "source_auth", "admin") == "user":
        # Adminless: the directory profile is read as the source's admin, and it was never migrated (USER_AUTH_OFF).
        services = tuple(s for s in services if s != "directory")
    # Chat is checked per user, and only where it is part of this migration (chat_in_scope). Where it is not,
    # the user's old Chat verdict and queue rows are retired: 8 verdicts and 41 rows from before Chat went
    # opt-in kept users INCOMPLETE for a service nobody was migrating (account 3, 8 Nov 2026).
    no_chat = set()
    if "chat" in services:
        no_chat = {u for u in chosen if not chat_in_scope(db, settings, u)}
        retire_chat(db, no_chat)
    # Each user's own services: all of them, or (services_for, the repair backlog) only those with something
    # open -- a user whose findings are all in Drive does not have its whole mailbox re-read before a repair.
    expected, off = {}, not_there(db.conn)      # what the old account does not have (any more) keeps its last verdict (lesson 316)
    for u in chosen:
        allowed = tuple(x for x in services if (u, x) not in off and (x != "chat" or u not in no_chat))
        mine = tuple(x for x in allowed if services_for is None or x in set(services_for(u)))
        expected[u] = mine or allowed
    report = {"generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
              "accountId": getattr(settings, "account_id", None),
              "sourceDomain": settings.source_domain, "targetDomain": settings.target_domain,
              "sampleLimit": getattr(settings, "sample_limit", None), "verifyLimit": limit, "services": list(services),
              "users": {}, "evidence": [], "notes": []}
    import verification_provenance as provenance
    run_provenance = provenance.begin(HERE, chosen, services, limit=limit)
    report["provenance"] = run_provenance
    # Users side by side (VERIFY_WORKERS): a check is mostly waiting on Google, and
    # one user at a time made "verify everything" on 300 users a matter of days.
    # Each user is handed to on_user the moment it is done, so the page fills in
    # as it goes and a run cut short keeps what it found.
    import threading
    from concurrent.futures import ThreadPoolExecutor

    lock, done = threading.Lock(), {}
    started_users: set[str] = set()
    activity: dict[str, dict] = {}
    stop_heartbeats = threading.Event()
    progress_lock = threading.Lock()

    def emit(message: str) -> None:
        # Multiple user workers share one transcript. Keep every progress record a single
        # intact line so the UI parser and the operator can trust the current state.
        with progress_lock:
            progress(message)

    def stats_line(st: dict, items_done: int, now: float) -> str:
        """The verifier's own account of itself: verified/identical/different/unverified, what is queued
        for retry, the document in hand and how long, the last success, the breaker states and the
        phase -- a live request, a retry wait, a breaker cooldown or between documents -- so a stuck
        worker reads differently from one that is waiting on purpose."""
        wall = time.time()
        since = lambda t: (f"{int(wall - t)}s" if t else "-")
        return (f"verified={st['verified']} identical={st['identical']} different={st['different']} "
                f"unverified={st['unverified']} pendingRetry={st['pendingRetry']} phase={st['phase']} "
                f"retryAttempt={st['retryAttempt']} retryDelay={int(st['retryDelay'])}s "
                f"lastApiStatus={st['lastApiStatus'] if st['lastApiStatus'] is not None else '-'} "
                f"circuitBreakerState={','.join(f'{k}:{v}' for k, v in sorted(st['breakers'].items())) or 'closed'} "
                f"currentDocument={st['currentDocument'] or '-'} currentDocumentMimeType={st['currentMime'] or '-'} "
                f"currentDocumentElapsed={since(st['currentSince'])} "
                f"lastSuccessfulDocument={st['lastSuccessfulDocument'] or '-'} "
                f"lastSuccessfulComparison={since(st['lastSuccessAt'])} ago")

    def heartbeat() -> None:
        while not stop_heartbeats.wait(60):
            now = time.monotonic()
            with lock:
                reportable = []
                for user, state in activity.items():
                    if now - state["last_heartbeat"] >= 60:
                        state["last_heartbeat"] = now
                        reportable.append((user, state.copy()))
            for user, state in reportable:
                service_elapsed = int(now - state["service_started"])
                progress_text = (f"{state['items_completed']:,}"
                                 + (f"/{state['items_total']:,}" if state["items_total"] is not None else ""))
                last_api_age = (int(now - state["last_api_at"])
                                if state["last_api_at"] is not None else None)
                last_api = (f"{state['last_api_result']} {last_api_age}s ago"
                            if state["last_api_result"] and last_api_age is not None
                            else (state["last_api_result"] or "none yet"))
                no_item_progress = int(now - state["last_progress_at"])
                detail = (f"verify: heartbeat {user} | service={state['service']} "
                          f"| operation={state['operation']} | serviceElapsed={service_elapsed}s "
                          f"| items={progress_text} | apiAttempts={state['api_attempts']} "
                          f"httpCalls={state['http_calls']} retries={state['retry_rounds']} "
                          f"inFlight={state['in_flight']} "
                          f"| noItemProgress={no_item_progress}s | lastApi={last_api}")
                if state["in_flight"] and state["last_api_started"] is not None:
                    detail += f" apiOpenFor={int(now - state['last_api_started'])}s"
                if state.get("detail"):
                    detail += f" | currentItem={state['detail']}"
                if state.get("stats"):
                    detail += " | " + stats_line(state["stats"], state["items_completed"], now)
                if state["last_error"]:
                    error_age = int(now - state["last_error_at"])
                    detail += f" | lastError={state['last_error']} ({error_age}s ago)"
                emit(detail)

    heartbeat_thread = threading.Thread(target=heartbeat,
                                        name="verify-heartbeat", daemon=True)
    heartbeat_thread.start()

    # Verification spends most of its time waiting for Google API responses, so
    # user-level concurrency is the useful speed knob. In auto mode, size the pool
    # to the work actually waiting, up to a conservative ceiling. A smaller user
    # selection never starts idle workers; a large account does not exceed the cap.
    max_workers = 4
    try:
        # The setting IS the ceiling (default 4). It was min(4, setting): VERIFY_MAX_WORKERS=8 on the box never
        # raised it, and a full check of 300 users ran 4 at a time on an idle 8-core box (8 Dec 2026).
        max_workers = max(1, int(os.getenv("VERIFY_MAX_WORKERS", str(max_workers)) or max_workers))
    except (TypeError, ValueError):
        pass
    worker_setting = (os.getenv("VERIFY_WORKERS", "auto") or "auto").strip().lower()
    if worker_setting == "auto":
        workers = min(max_workers, max(1, len(chosen)))
        worker_mode = "auto"
    else:
        try:
            requested_workers = int(worker_setting)
        except (TypeError, ValueError):
            requested_workers = max_workers
        workers = min(max_workers, max(1, min(len(chosen) or 1, requested_workers)))
        worker_mode = "configured"
    emit(f"VERIFY START: {len(chosen)} user(s), {len(services)} service(s) each, "
         f"{workers} worker(s), mode={worker_mode}, maxWorkers={max_workers}, "
         f"pendingUsers={len(chosen)}, checkLimit={'all' if limit is None else limit}")

    def emit_scheduler() -> None:
        with lock:
            active_count = len(started_users) - len(done)
            pending_count = max(0, len(chosen) - len(started_users))
            completed_count = len(done)
        emit(f"verify: scheduler activeUsers={active_count} pendingUsers={pending_count} "
             f"completedUsers={completed_count} workers={workers} maxWorkers={max_workers}")

    def activity_event(user: str, event: str, **details) -> None:
        should_log = False
        line = ""
        with lock:
            state = activity.get(user)
            if not state:
                return
            now = time.monotonic()
            operation = details.get("operation")
            if operation:
                state["operation"] = operation
            if details.get("item") is not None:
                state["detail"] = str(details["item"])[:180]
            if event == "start":
                state["api_attempts"] += max(1, int(details.get("request_count", 1) or 1))
                state["http_calls"] += 1
                if int(details.get("attempt", 1) or 1) > 1:
                    state["retry_rounds"] += 1
                state["in_flight"] += 1
                state["last_api_started"] = now
            elif event == "finish":
                state["in_flight"] = max(0, state["in_flight"] - 1)
                state["last_api_at"] = now
                if details.get("error"):
                    state["last_api_result"] = "error"
                    state["last_error"] = details["error"]
                    state["last_error_at"] = now
                else:
                    state["last_api_result"] = "ok"
            elif event == "progress" and "stats" in details:
                # A file compared is progress too: the item count moves a batch at a time, and a batch of 20
                # slow files read as a 640s stall while 25 of them were verified (c08/c09, 21 Nov 2026).
                done = lambda s: sum((s or {}).get(k, 0) for k in ("verified", "unverified"))  # noqa: E731
                if done(details["stats"]) > done(state.get("stats")):
                    state["last_progress_at"] = now
                state["stats"] = details["stats"]
                return
            elif event == "progress":
                completed = details.get("completed")
                total = details.get("total")
                if completed is not None:
                    state["items_completed"] = max(0, int(completed))
                state["items_total"] = max(0, int(total)) if total is not None else None
                state["last_progress_at"] = now
                bucket = (int(completed) // VERIFY_PROGRESS_EVERY
                          if completed is not None else None)
                if bucket is not None and (
                        bucket > state["last_logged_bucket"]
                        or (total is not None and completed >= total)):
                    state["last_logged_bucket"] = bucket
                    should_log = True
                    line = (f"verify: progress {user} | service={state['service']} "
                            f"| operation={state['operation']} | items={state['items_completed']:,}"
                            + (f"/{state['items_total']:,}" if state["items_total"] is not None else ""))
        if should_log:
            emit(line)

    def one(u: str) -> None:
        _stop_check()
        if repair_after_user_pending_deploy():
            # A deploy is waiting for an idle box: finish the users already under way, take no new one. This
            # user stays due and is picked up by the next batch.
            emit(f"verify: {u} not started: a deploy is waiting; it stays due for the next batch")
            return
        with lock:
            started_users.add(u)
        emit_scheduler()
        emit(f"verify: {u}")
        v = Verifier(auth, db, settings, u, ident[u], retry=retry, limit=limit,
                     on_api_attempt=lambda event, **details: activity_event(u, event, **details),
                     on_progress=lambda **details: activity_event(u, "progress", **details))
        per = {}
        mine = expected[u]
        for service_index, svc in enumerate(mine, 1):
            _stop_check()
            now = time.monotonic()
            with lock:
                activity[u] = {"service": svc, "started": now,
                               "service_started": now, "last_heartbeat": now,
                               "operation": f"{svc} initialising", "detail": "", "api_attempts": 0,
                               "http_calls": 0, "retry_rounds": 0, "in_flight": 0, "last_api_started": None,
                               "last_api_at": None, "last_api_result": "", "last_error": "",
                               "last_error_at": now,
                               "items_completed": 0, "items_total": None,
                               "last_progress_at": now, "last_logged_bucket": -1}
            emit(f"verify: {u} | service {service_index} of {len(mine)} {svc} started")
            v._report_progress(f"{svc} initialising", 0, None)
            service_started = time.monotonic()
            service_started_at = provenance.utc()
            v.seen = Seen()
            try:
                per[svc] = getattr(v, svc)()
                import verification_coverage as coverage
                if svc in ("drive", "calendar"):
                    coverage.add(v, per[svc], svc + ".coverage", "Migration scope inventory",
                                 lambda: (getattr(coverage, svc)(v, per[svc]) or coverage.check(
                                     svc + ".inventoryRead", "Scope inventory read", "MATCHED")))
                try:
                    set_apart(v, svc, per[svc], service_started_at)
                except Exception:      # noqa: BLE001 - everything stays a finding then, and the next check tells
                    log.exception("[%s] %s: what they changed themselves could not be told from a fault", u, svc)
                    per[svc].pop("stamp", None)
                coverage.finish(per[svc], svc)
                if per[svc].get("goneFromSource"):
                    per[svc]["notes"].append(f"{per[svc]['goneFromSource']} item(s) deleted from the source, or put in the "
                                             "bin there, since they were migrated: nothing left to compare")
            except Exception as exc:      # noqa: BLE001 - one service failing must not lose the rest
                r = Verifier._blank()
                r["errors"].append(f"{svc} could not be verified: {type(exc).__name__}: {str(exc)[:160]}")
                per[svc] = r
            if not service_complete(per[svc]) and off_there(auth, u, svc):
                # Gone since the last run was told, or while this was read: as above, what was compared last stands. The next
                # run records it. Written over, that verdict could never have been had again (lesson 325).
                del per[svc]
                mine = expected[u] = tuple(s for s in expected[u] if s != svc)
                with lock:
                    activity.pop(u, None)
                emit(f"verify: {u} | {svc} is not in the old Workspace any more; the last comparison stands")
                continue
            per[svc]["provenance"] = provenance.for_service(
                {**run_provenance, "services": list(mine)}, u, ident[u], svc, service_started_at)
            elapsed = time.monotonic() - service_started
            with lock:
                state = activity.pop(u, {})
            if on_service:
                try:
                    on_service(u, svc, per[svc])
                except Exception as exc:  # noqa: BLE001 - a ledger save failure is not a pass
                    per[svc]["errors"].append(f"could not save this service's verification: "
                                               f"{type(exc).__name__}: {str(exc)[:140]}")
            service_verdict, _ = verdict_of({u: {svc: per[svc]}}, (svc,))
            completion = "COMPLETE" if service_complete(per[svc]) else "INCOMPLETE"
            emit(f"verify: {u} | {svc} finished in {elapsed:.1f}s; "
                 f"completion={completion}; verdict={service_verdict}; "
                 f"{per[svc]['checked']} checked, {per[svc]['identical']} identical, "
                 f"{len(per[svc]['differences'])} difference(s), {len(per[svc]['missing'])} missing, "
                 f"{len(per[svc]['errors'])} incomplete/error(s), "
                 f"{state.get('api_attempts', 0)} API request attempt(s) over "
                 f"{state.get('http_calls', 0)} HTTP call(s), "
                 f"{state.get('retry_rounds', 0)} retry round(s)")
        evidence = [{"user": u, **e} for e in v.evidence]
        if on_user:
            followup = on_user(u, per)
            if followup is not None:
                per = followup["users"][u]
                rechecked = followup.get("recheckedServices", mine)
                evidence = ([e for e in evidence if e.get("service") not in rechecked]
                            + followup.get("evidence", []))
        with lock:
            done[u] = (per, evidence)
            finished = len(done)
        emit_scheduler()
        user_verdict, _ = verdict_of({u: per}, mine)
        user_completion = ("INCOMPLETE" if len(per) != len(mine)
                           or any(not service_complete(r) for r in per.values()) else "COMPLETE")
        emit(f"verify: [{finished}/{len(chosen)}] {u} checked; completion={user_completion}; "
             f"verdict={user_verdict}")

    def tracked_one(user):
        import metrics
        metrics.METRICS.worker_started(workers)
        try:
            return one(user)
        finally:
            metrics.METRICS.worker_finished()

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(tracked_one, chosen))
    finally:
        stop_heartbeats.set()
        heartbeat_thread.join(timeout=2)
    for u in chosen:                  # the chosen order, not the finishing order
        if u in done:
            report["users"][u] = done[u][0]
            report["evidence"] += done[u][1]
    service_count = sum(len(per) for per in report["users"].values())
    incomplete_users = sum(
        1 for u, per in report["users"].items()
        if len(per) != len(expected.get(u, services)) or any(not service_complete(r) for r in per.values())
    )
    report["coverage"] = {
        "usersExpected": len(chosen), "usersCompleted": len(report["users"]),
        "servicesExpected": sum(len(expected[u]) for u in chosen), "servicesCompleted": service_count,
        "incompleteUsers": incomplete_users,
        "completion": "COMPLETE" if chosen and len(report["users"]) == len(chosen) and not incomplete_users else "INCOMPLETE",
    }
    report["provenance"]["finishedAt"] = provenance.utc()
    report["verdict"], report["reasons"] = _verdict_by_user(report["users"], expected, services)
    for u, per in report["users"].items():
        for svc, r in per.items():
            if r["checked"] == 0 and not r["errors"] and not r.get("emptySource"):
                r["notes"].append("nothing was copied for this service, so there was nothing to check")
    tot = {"checked": 0, "identical": 0, "differences": 0, "missing": 0, "duplicates": 0, "extras": 0,
           "notCopied": 0, "errors": 0, "filesOpened": sum(1 for e in report["evidence"] if e.get("opened") and e["service"] == "drive"),
           "bytesCompared": sum(e.get("bytes", 0) for e in report["evidence"] if e.get("opened"))}
    for per in report["users"].values():
        for r in per.values():
            tot["checked"] += r["checked"]; tot["identical"] += r["identical"]
            for k in ("differences", "missing", "duplicates", "extras", "notCopied", "errors"):
                tot[k] += len(r[k])
    report["totals"] = tot
    if not any(expected.values()):
        report["verdict"] = "INCOMPLETE"
        report["reasons"].append("no mapped users or services were selected for verification")
    # verdict_of already rejects unconfirmed zero checks. A source explicitly
    # confirmed empty must not be downgraded by a second zero-total rule.
    report["notes"].append("Nothing was written to either tenant.")
    report["notes"].append("Items are paired using the migration ledger; every property of each pair is read fresh "
                           "from both tenants. Items the sample did not copy are not expected on the target.")
    if report["sampleLimit"]:
        report["notes"].append(f"This was a sample: at most {report['sampleLimit']} items of each service per user.")
    if limit:
        report["notes"].append(f"Verified a sample: up to {limit} of each kind of item per user, evenly spread. "
                               "A difference outside the sample would not be seen.")
    return report


def to_markdown(report: dict) -> str:
    t = report["totals"]
    L = [f"# One-to-one verification: {report['verdict']}", "",
         f"- {report['sourceDomain']} -> {report['targetDomain']}, account {report['accountId']}",
         f"- generated {report['generatedAt']}; services {', '.join(report['services'])}; "
         f"users {len(report['users'])}" + (f"; sample of {report['sampleLimit']} per service" if report.get("sampleLimit") else "")
         + (f"; checked up to {report['verifyLimit']} of each kind per user" if report.get("verifyLimit") else ""),
         f"- completion {report.get('coverage', {}).get('completion', 'UNKNOWN')}; "
         f"users {report.get('coverage', {}).get('usersCompleted', len(report['users']))}/"
         f"{report.get('coverage', {}).get('usersExpected', len(report['users']))}; "
         f"services {report.get('coverage', {}).get('servicesCompleted', 'unknown')}/"
         f"{report.get('coverage', {}).get('servicesExpected', 'unknown')}",
         f"- **{t['identical']:,} of {t['checked']:,}** paired items identical; {t['filesOpened']:,} Drive files opened "
         f"and compared; {t['bytesCompared']:,} bytes read from each side",
         f"- differences {t['differences']}, missing on target {t['missing']}, duplicates {t['duplicates']}, "
         f"strays on target {t['extras']}, unresolved copy or access findings {t['notCopied']}, checks that could not be made {t['errors']}", ""]
    if report["reasons"]:
        L += ["## Why not IDENTICAL", ""] + [f"- {r}" for r in report["reasons"]] + [""]
    for user, per in report["users"].items():
        L += [f"## {user}", "", "| service | completion | checked | identical | differences | missing | duplicates | strays | copy or access findings | could not check |",
              "|---|---|---|---|---|---|---|---|---|---|"]
        for svc, r in per.items():
            completion = "COMPLETE" if service_complete(r) else "INCOMPLETE"
            L.append(f"| {svc} | {completion} | {r['checked']} | {r['identical']} | {len(r['differences'])} | {len(r['missing'])} | "
                     f"{len(r['duplicates'])} | {len(r['extras'])} | {len(r['notCopied'])} | {len(r['errors'])} |")
        L.append("")
        for svc, r in per.items():
            for label in ("differences", "missing", "duplicates", "notCopied", "extras", "errors"):
                for item in r[label][:25]:
                    L.append(f"- **{svc} / {label}**: {json.dumps(item, default=str)[:400]}")
            for item in [i for found in (r.get("theirs") or {}).values() for i in found][:25]:
                L.append(f"- **{svc} / changed in the new account**: {json.dumps(item, default=str)[:400]}")
            for n in r["notes"][:10]:
                L.append(f"- {svc} note: {n}")
            if r.get("copyResolutions"):
                L += ["", f"### {svc}: retained target copies", "",
                      "Copy presence does not resolve source authorization or original sharing. Content comparison scope is shown separately.", ""]
                for copy in r["copyResolutions"]:
                    link = f"[Open copy]({copy['targetUrl']})" if copy.get("targetUrl") else "No readable copy confirmed"
                    L.append(f"- **{copy['label']}** — {copy['source']}: {link}. "
                             f"{copy['contentScope']} Checked {copy['checkedAt']}.")
        L.append("")
    opened = [e for e in report["evidence"] if e.get("opened")][:60]
    if opened:
        L += ["## What was opened", "", "| user | service | item | how | bytes | sha256 |", "|---|---|---|---|---|---|"]
        L += [f"| {e['user'].split('@')[0]} | {e['service']} | {str(e.get('name'))[:40]} | {e.get('how', '')[:50]} | "
              f"{e.get('bytes', '')} | {e.get('sha256', '')} |" for e in opened]
        L.append("")
    L += ["## Notes", ""] + [f"- {n}" for n in report["notes"]]
    return "\n".join(L) + "\n"


def quick_dir(account_id) -> str:
    return os.path.join(HERE, "logs", "quick", "_none" if account_id is None else str(account_id))


def save(report: dict, base: str | None = None) -> tuple[str, str]:
    d = base or quick_dir(report.get("accountId"))
    os.makedirs(d, exist_ok=True)
    from uuid import uuid4
    stamp = report["generatedAt"].replace(":", "").replace("-", "") + "-" + uuid4().hex[:12]
    jp, mp = os.path.join(d, f"quick-{stamp}.json"), os.path.join(d, f"quick-{stamp}.md")
    with open(jp, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1, default=str)
    with open(mp, "w", encoding="utf-8") as fh:
        fh.write(to_markdown(report))
    for name, src in (("latest.json", jp), ("latest.md", mp)):
        import tempfile
        fd, tmp = tempfile.mkstemp(prefix=name + ".", suffix=".tmp", dir=d)
        try:
            with open(src, "rb") as a, os.fdopen(fd, "wb") as b:
                b.write(a.read())
            os.replace(tmp, os.path.join(d, name))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    return jp, mp


def latest(account_id, base: str | None = None) -> dict | None:
    try:
        with open(os.path.join(base or quick_dir(account_id), "latest.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def verify_dir(account_id) -> str:
    return os.path.join(HERE, "logs", "verify", "_none" if account_id is None else str(account_id))


def save_user_results(db, report: dict) -> None:
    """One row per (user, service) in the account's own database, so the verification page and the
    user's row in a migration can say what was last found without reading a report file."""
    for user, per in report["users"].items():
        import verification_repairs
        from parity_diagnostics import diagnose
        verification_repairs.enqueue_findings(db, user, per)
        for svc, r in per.items():
            remember(db, user, svc, r)
            verdict, _ = verdict_of({user: {svc: r}}, (svc,))
            if verdict == "IDENTICAL" and r["checked"] == 0 and not r.get("emptySource"):
                verdict = "INCOMPLETE"          # nothing checked is not a pass (an empty source is)
            if svc == "gmail" and verdict == "IDENTICAL" and service_complete(r) and not r.get("sampled") and r.get("sourceCoverage"):
                started = (r.get("provenance") or {}).get("serviceStartedAt")
                if started and hasattr(db, "write"):
                    with db.write() as conn:
                        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='migration_item_receipts'").fetchone():
                            conn.execute("UPDATE migration_item_receipts SET status='RECHECKED_BY_FULL_VERIFICATION' "
                                         "WHERE source_user=? AND service='gmail' AND status='NEEDS_RECHECK' "
                                         "AND verified_at<=? AND EXISTS (SELECT 1 FROM id_mapping m WHERE "
                                         "m.source_user=migration_item_receipts.source_user AND m.source_id=migration_item_receipts.source_id "
                                         "AND m.target_id=migration_item_receipts.target_id AND m.type='message')", (user, started))
            db.save_user_verification(user, svc, verdict, r["checked"], r["identical"],
                                      (r.get("sampled") or {}).get("of"), {
                "completion": "COMPLETE" if service_complete(r) else "INCOMPLETE",
                "diagnostics": diagnose(svc, r),
                "counts": {k: len(r[k]) for k in ("differences", "missing", "duplicates", "extras", "notCopied", "errors")},
                **{k: r[k][:25] for k in ("differences", "missing", "duplicates", "notCopied", "errors")},
                "extras": r["extras"][:10], "notes": r["notes"][:10], "sampled": r.get("sampled"),
                **{key: r.get(key) for key in ("scopeVersion", "coverageComplete", "checks", "sharing", "sourceInventory", "emptySource", "cache", "copyResolutions", "provenance")}})


def verify_user(auth, db, settings, source_user: str, services, limit: int | None, retry=lambda f: f) -> str | None:
    """Verify what one user's migration just finished, and record it. Returns the verdict, or None
    when it could not be run -- never raises: it runs on the heels of a migration worker and a
    failed check must not become a failed migration."""
    try:
        report = run(auth, db, settings, [source_user], tuple(services), retry, lambda *_: None, limit,
                     on_service=lambda user, service, result: save_user_results(
                         db, {"users": {user: {service: result}}}))
        save_user_results(db, report)
        log.info("[%s] verified %s: %s (%d of %d identical)", source_user, ",".join(services), report["verdict"],
                 report["totals"]["identical"], report["totals"]["checked"])
        return report["verdict"]
    except Exception:      # noqa: BLE001
        log.exception("[%s] verification could not be run", source_user)
        return None


def run_and_save(auth, db, settings, users=None, services=ALL_SERVICES, retry=lambda f: f, progress=print,
                 limit: int | None = None, base: str | None = None,
                 repair_after_user: bool = False, scope_to_findings: bool = False,
                 repair_requested: bool = False) -> dict:
    # Persist each finished service while a large user is still in progress. If the process
    # is stopped or a later service cannot be checked, completed services remain current in
    # the One-to-one page instead of disappearing with that user's unfinished worker.
    callback = None
    import job_admission
    finished = repair_after_user and job_admission.finished(getattr(settings, "account_id", None))
    if finished:
        progress(f"verification: repairs stay off: {finished}")
        repair_after_user = False
    if repair_after_user:
        import verification_repairs
        verification_repairs.enable(db)
        callback = lambda user, per: verification_repairs.finished_user(
            auth, db, settings, user, per, limit, retry, progress, requested=repair_requested)
    services_for = None
    if scope_to_findings:
        import verification_repairs
        services_for = lambda user: verification_repairs.services_to_check(db, user, services)  # noqa: E731
    report = run(auth, db, settings, users, services, retry, progress, limit,
                 on_user=callback, services_for=services_for,
                 on_service=lambda user, service, result: save_user_results(
                     db, {"users": {user: {service: result}}}))
    if repair_after_user:
        report["notes"] = [n for n in report["notes"] if n != "Nothing was written to either tenant."]
        report["notes"].append("Verification reads both tenants. Supported repairs write only to the target; "
                               "each attempt and recheck is recorded in the per-user repair history.")
    jp, mp = save(report, base)
    coverage = report["coverage"]
    totals = report["totals"]
    progress(f"verification: completion={coverage['completion']} verdict={report['verdict']} -- "
             f"users {coverage['usersCompleted']}/{coverage['usersExpected']}; "
             f"services {coverage['servicesCompleted']}/{coverage['servicesExpected']}; "
             f"{totals['identical']} of {totals['checked']} identical, "
             f"{totals['differences']} differences, {totals['missing']} missing, "
             f"{totals['errors']} check error(s); report saved to {os.path.relpath(mp, HERE)}")
    return report


def main(argv=None) -> int:
    import argparse
    limit_arenas()      # before any worker thread exists: pools are made per thread as they start
    # The verifier only reads: a hung request must not hold a worker for the engines' 300 s.
    os.environ.setdefault("GOOGLE_HTTP_TIMEOUT_SEC", os.getenv("VERIFY_HTTP_TIMEOUT_SEC", "90"))
    # Reading a large Doc, Slides deck or Sheet takes longer than 90 s; everything else keeps the short bound.
    for api in ("DOCS", "SLIDES", "SHEETS"):
        os.environ.setdefault("GOOGLE_HTTP_TIMEOUT_SEC_" + api, os.getenv("VERIFY_NATIVE_HTTP_TIMEOUT_SEC", "200"))

    from auth import AuthManager
    from config import Settings
    from db import MigrationDB
    from resilience import retry_on_google_error
    ap = argparse.ArgumentParser(description="Verify a migration one to one; optionally repair supported target differences per user.")
    ap.add_argument("--account-id", type=int)
    ap.add_argument("--user", action="append", help="limit to these source users")
    ap.add_argument("--services", default=",".join(ALL_SERVICES))
    ap.add_argument("--limit", type=int, help="check only this many of each kind of item per user, evenly spread")
    ap.add_argument("--scope-to-findings", action="store_true",
                    help="check each user only on services with something open (the repair backlog's own pass)")
    ap.add_argument("--repair-requested", action="store_true",
                    help="an operator asked for this repair by name: it runs even while automatic repair is paused")
    ap.add_argument("--repair-after-user", action="store_true",
                    help="repair supported findings and recheck each user immediately after verification")
    a = ap.parse_args(argv)
    services = ALL_SERVICES if a.services.strip() == "all" else tuple(s.strip() for s in a.services.split(","))
    # An unknown name used to be dropped silently: the A/B's `--services all` checked nothing in any
    # arm, and each arm read whatever rows some other verify had left.
    unknown = sorted(set(services) - set(ALL_SERVICES))
    if unknown:
        ap.error(f"unknown service(s) {', '.join(unknown)}; choose from {', '.join(ALL_SERVICES)}, or all")
    settings = Settings(account_id=a.account_id)
    # The scopes a credential carries follow these flags (config.source_scopes), and main.py switches
    # them on for the services a run names. Without this, reading contacts or tasks is a 403.
    settings.migrate_contacts = settings.migrate_contacts or "contacts" in services
    settings.migrate_tasks = settings.migrate_tasks or "tasks" in services
    if why := user_signin.nobody(settings):
        print("NOT READY: " + why, flush=True)
        return 2
    db = MigrationDB(settings.db_path)
    # flush: a job's output is a file, and a buffered "verify: <user>" line made a
    # working run look frozen for half an hour.
    import main as migration_main
    migration_main._install_signal_handlers()
    try:
        run_and_save(AuthManager(settings), db, settings, a.user, services,
                     retry=retry_on_google_error(
                         max_retries=settings.max_retries,
                         # One document may spend at most this long on retries and waits, a Retry-After
                         # included: a Docs 503 held info@s. at item 326 of 1,403 for 27 minutes.
                         max_elapsed=float(os.getenv("VERIFY_RETRY_MAX_ELAPSED_SEC", "180"))),
                     progress=lambda m: print(m, flush=True),
                     limit=a.limit, base=verify_dir(a.account_id),
                     repair_after_user=a.repair_after_user, scope_to_findings=a.scope_to_findings,
                     repair_requested=a.repair_requested)
    except (VerificationCancelled, KeyboardInterrupt):
        if a.repair_after_user:
            import verification_repairs
            verification_repairs.pause(db)
        print("verification stopped; completed service results kept; automatic backfill paused until the next launch", flush=True)
        return 130
    finally:
        db.close()
    # 0 whenever the check RAN. The verdict is in the report, not the exit code: a
    # non-zero exit reads as a crash to everything that watches jobs (run_watch opens an
    # incident for it), and "the migration has differences" is a finding, not a crash.
    return 0


if __name__ == "__main__":
    import job_exit
    job_exit.run(main)      # the exit is known even if the API that started this restarted
